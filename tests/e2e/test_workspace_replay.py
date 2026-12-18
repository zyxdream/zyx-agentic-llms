"""Real Redis/Celery/SQL replay; only identity and paid provider boundaries are mocked."""
import io
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from types import SimpleNamespace
import uuid

import pytest
import redis
from celery.contrib.testing.worker import start_worker
from backend.app import create_app
from backend.config import app_settings
from backend.database import db
from backend.models import User, WorkspaceRun, AgentArtifact, AgentStep, ChatThread
from backend import agent_tasks, workspace_runs, document_preparation_routes
from backend.workspace import routes, state
from backend.ai import base
from backend.util import document_drafts, preparation_summary
from tests.test_document_preparation import prepared_provider

pytestmark=pytest.mark.skipif(os.getenv('ZYX_REPLAY_E2E')!='1',reason='Set ZYX_REPLAY_E2E=1 for an owned local Redis/Celery replay.')

@pytest.fixture(scope='module')
def owned_redis(tmp_path_factory):
    executable=shutil.which('redis-server')
    if not executable:pytest.fail('redis-server is required for the requested replay suite')
    root=tmp_path_factory.mktemp('replay-redis')
    with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    with (root/'redis.log').open('w') as log:
        process=subprocess.Popen([executable,'--bind','127.0.0.1','--port',str(port),'--save','','--appendonly','no','--dir',str(root)],stdout=log,stderr=subprocess.STDOUT)
        client=redis.Redis(host='127.0.0.1',port=port,socket_connect_timeout=1)
        try:
            deadline=time.monotonic()+5
            while True:
                try:
                    if client.ping():break
                except redis.ConnectionError:
                    if time.monotonic()>deadline:pytest.fail('The owned replay Redis did not start')
                    time.sleep(.02)
            yield f'redis://127.0.0.1:{port}/0'
        finally:
            client.close();process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)

class Replay:
    def __init__(self,app,client):
        self.app,self.client=app,client
        self.actions=[];self.calls=0;self.events=[];self.fail_once=False;self.timings={}
    def decisions(self,request):
        if self.fail_once:
            self.fail_once=False
            raise RuntimeError('Injected replay provider interruption')
        action=self.actions[self.calls];self.calls+=1
        if callable(action):action=action(request)
        name,args=action
        return {'status':'completed','output':[{'type':'function_call','call_id':f'call_{self.calls}','name':name,'arguments':json.dumps(args)}]}
    def create_chat(self):
        p=self.client.post('/api/workspace/projects',json={'name':'Replay Project'});assert p.status_code==201
        c=self.client.post(f"/api/workspace/projects/{p.json['id']}/conversations",json={'name':'Replay Conversation'});assert c.status_code==201
        self.chat=c.json['id'];self.url=f'/api/workspace/conversations/{self.chat}'
    def submit(self,query='Replay assignment',**extra):
        value=self.client.post(self.url+'/runs',json={'query':query,**extra})
        assert value.status_code==202,value.json
        self.run_id=value.json['run_id'];return value.json
    def progress(self):
        value=self.client.get('/api/workspace/runs/'+self.run_id);assert value.status_code==200,value.json;return value.json
    def wait(self,status,timeout=15):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            value=self.progress()
            if value['status']==status:return value
            if value['status'] in {'completed','failed','cancelled'} and value['status']!=status:pytest.fail(f"Expected {status}: {value}")
            time.sleep(.02)
        pytest.fail(f'Timed out waiting for {status}: {self.progress()}')
    def history(self):return self.client.get(self.url).json
    def gate(self,name,args):
        entered,released=threading.Event(),threading.Event();self.events.append(released)
        def blocked(request):
            entered.set()
            if not released.wait(10):raise RuntimeError('Replay gate was not released')
            return name,args
        return blocked,entered,released

@pytest.fixture
def replay(tmp_path,monkeypatch,owned_redis,request):
    queue='zyx-agentic-llms.e2e.replay.'+uuid.uuid4().hex
    celery_config={**app_settings()['CELERY'],'broker_url':owned_redis,'result_backend':owned_redis,
        'task_default_queue':queue,'task_default_exchange':queue,'task_default_routing_key':queue,
        'broker_transport_options':{'global_keyprefix':queue+':'},'result_backend_transport_options':{'global_keyprefix':queue+':'},
        'worker_prefetch_multiplier':1,'worker_hijack_root_logger':False,'broker_heartbeat':0}
    app=create_app(dict(TESTING=True,SQLALCHEMY_DATABASE_URI='sqlite:///'+str(tmp_path/'replay.db'),
        DOCUMENT_PREPARATION_SOURCE_DIR=str(tmp_path/'sources'),AGENT_PYTHON_STORAGE_DIR=str(tmp_path/'python'),
        DOCUMENT_EXPORT_STORAGE_DIR=str(tmp_path/'exports'),WORKSPACE_DOCUMENT_EXPORT_DIR=str(tmp_path/'exports'),
        CELERY=celery_config,E2E_CELERY_QUEUE=queue,E2E_REDIS_URL=owned_redis))
    for endpoint,fn in list(app.view_functions.items()):
        if endpoint.startswith(('workspace.','workspace_services.','document_preparation.')):app.view_functions[endpoint]=fn.__wrapped__
    for module in [routes,workspace_runs,document_preparation_routes]:monkeypatch.setattr(module,'current_user',SimpleNamespace(id=1))
    with app.app_context():
        db.create_all();db.session.add(User(id=1,email='replay@example.test'));db.session.commit()
    value=Replay(app,app.test_client())
    monkeypatch.setattr(base,'responses_completion',value.decisions)
    monkeypatch.setattr(base,'get_openai_client',lambda:pytest.fail('A replay attempted a paid provider call'))
    monkeypatch.setattr(base,'chat_completion_parse',lambda prompt,schema,**kw:schema(explicit_editor_write_requested=True, explicit_editor_change_prohibited=False, source_preservation_requested=False, reason='Replay assignment permits editing.',supporting_wording=''))
    monkeypatch.setattr(preparation_summary,'_call',prepared_provider)
    monkeypatch.setattr(document_drafts,'resolve_court_settings',lambda *a,**kw:{'structural':{},'layout':{}})
    monkeypatch.setattr(state,'_enqueue_brief_update',lambda *a,**kw:None)
    celery=app.extensions['celery'];celery.loader.import_default_modules()
    # Celery configures process logging. Restore the caller's level so later tests
    # and applications do not silently lose warning diagnostics.
    root_level=logging.getLogger().level
    try:
        with start_worker(celery,pool='solo',concurrency=1,loglevel='WARNING',perform_ping_check=False,queues=[queue,queue+'.documents'],shutdown_timeout=12):
            try:value.create_chat();yield value
            finally:
                for event in value.events:event.set()
    finally:
        logging.getLogger().setLevel(root_level)
        with app.app_context():db.session.remove();db.engine.dispose()
        report=Path(__file__).resolve().parents[2]/'artifacts/workspace-replay/worker-metrics'
        report.mkdir(parents=True,exist_ok=True)
        (report/(hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:16]+'.json')).write_text(json.dumps({'test':request.node.nodeid,'controller_calls':value.calls,**value.timings},indent=2))

def outputs(request):
    return [json.loads(item['output']) for item in request['input'] if item.get('type')=='function_call_output']
def complete(response='Replay completed',candidate=None):return ('complete_task',{'response':response,'candidate_id':candidate})

def test_real_queue_conversation_completion_reload_and_idempotency(replay):
    replay.actions=[('list_documents',{}),complete()]
    replay.submit(run_id='wf_redis_replay')
    replay.wait('completed')
    assert replay.history()['history'][0]['response']=='Replay completed'
    assert len(replay.history()['history'])==1
    replay.submit(run_id='wf_redis_replay')
    assert replay.wait('completed')['successful']
    assert replay.calls==2 and len(replay.history()['history'])==1

def test_real_queue_clarification_reload_and_resume(replay):
    replay.actions=[('request_user_input',{'question':'Which audience?','options':['Internal']}),
        lambda req:complete('Audience: '+outputs(req)[-1]['answer'])]
    replay.submit();replay.wait('awaiting_user_confirmation')
    assert replay.history()['active_run']['value']['confirmation']['message']=='Which audience?'
    assert replay.client.post('/api/workspace/runs/'+replay.run_id+'/confirm',json={'decision':{'answer':'Internal team'}}).status_code==200
    replay.wait('completed');assert replay.history()['history'][0]['response']=='Audience: Internal team'

@pytest.mark.parametrize('phase',['inflight','question'])
def test_real_queue_cancel_reload_retry_and_late_result_fencing(replay,phase):
    if phase=='inflight':
        blocked,entered,released=replay.gate(*complete('Late completion must not publish'))
        replay.actions=[blocked,complete('Retried assignment completed')]
        replay.submit();assert entered.wait(5)
    else:
        replay.actions=[('request_user_input',{'question':'Choose scope','options':[]}),complete('Retried assignment completed')]
        replay.submit();replay.wait('awaiting_user_confirmation')
    start=time.perf_counter()
    response=replay.client.post('/api/workspace/runs/'+replay.run_id+'/cancel');assert response.json['cancelled']
    replay.timings['cancel_seconds']=time.perf_counter()-start
    assert replay.timings['cancel_seconds']<2, 'Cancellation waited for the mocked provider'
    if phase=='inflight':released.set()
    assert replay.history()['active_run'] is None
    assert replay.history()['history'][0]['status']=='cancelled'
    time.sleep(.1)
    assert replay.progress()['status']=='cancelled'
    with replay.app.app_context():
        from backend.models import ConversationTurn
        assert ConversationTurn.query.count()==0
    assert replay.client.post('/api/workspace/runs/'+replay.run_id+'/retry').status_code==200
    if phase=='question':
        replay.wait('awaiting_user_confirmation')
        replay.client.post('/api/workspace/runs/'+replay.run_id+'/confirm',json={'decision':{'answer':'All sources'}})
    replay.wait('completed')
    assert len(replay.history()['history'])==1

def test_real_queue_provider_failure_explicit_retry_reuses_completed_steps(replay):
    replay.actions=[('list_documents',{}),complete()]
    original=replay.decisions
    def failure_after_observation(req):
        if replay.calls==1 and not getattr(replay,'injected',False):replay.injected=True;raise RuntimeError('Injected provider failure')
        return original(req)
    from unittest.mock import patch
    with patch.object(base,'responses_completion',failure_after_observation):
        replay.submit();replay.wait('failed')
        with replay.app.app_context():
            assert AgentStep.query.filter_by(name='list_documents',state='ready').count()==1
        replay.client.post('/api/workspace/runs/'+replay.run_id+'/retry')
        replay.wait('completed')
        with replay.app.app_context():assert AgentStep.query.filter_by(name='list_documents',state='ready').count()==1
        assert replay.calls==2

def test_real_queue_upload_read_draft_verify_publish_and_immutable_download(replay,monkeypatch):
    raw=b'Order total is 240 dollars. Payment is due only after acceptance.'
    group=replay.client.post('/api/workspace/upload-groups',json={'scope':'chat','scopeId':replay.chat,'selectionId':'replay-upload',
        'documents':[{'client_upload_id':'source','filename':'order.txt','file_size':len(raw)}]});assert group.status_code==201
    doc=group.json['documents'][0];source_id=doc['document_id']
    uploaded=replay.client.post('/api/workspace/upload-groups/'+group.json['group_id']+'/files',data={'clientUploadIds':json.dumps([doc['clientUploadId']]),'files':(io.BytesIO(raw),'order.txt')},content_type='multipart/form-data');assert uploaded.status_code==202
    deadline=time.monotonic()+15
    while time.monotonic()<deadline:
        catalog=replay.client.get('/api/workspace/document-preparation',query_string={'conversation_id':replay.chat}).json
        if catalog['documents'][0]['status']=='ready':break
        time.sleep(.02)
    assert catalog['documents'][0]['status']=='ready',catalog
    original_writer = document_drafts.write_document
    def writer(**kwargs):
        if kwargs['target'] is not None:
            return original_writer(**kwargs)
        assert '240' in json.dumps(kwargs['materials'])
        assert kwargs['materials'][0]['use_in_this_operation']=='Factual source for the payment condition.'
        return document_drafts.MarkdownDraftResult(title='Order report',markdown='# Order report\n\nTotal: $240. Payment requires acceptance.',update_court_format=False)
    monkeypatch.setattr(document_drafts,'write_document',writer)
    def parse(prompt, schema, **kwargs):
        if schema is document_drafts.MarkdownRevisionResult:
            return schema(mode='patch', title=None, markdown=None,
                replacements=[{'old_text':'Payment requires acceptance.',
                    'new_text':'Payment requires documented acceptance.', 'replace_all':False}],
                update_court_format=False)
        return schema(explicit_editor_write_requested=True, explicit_editor_change_prohibited=False, source_preservation_requested=False, reason='Replay permits editing.',supporting_wording='')
    monkeypatch.setattr(base,'chat_completion_parse',parse)
    monkeypatch.setattr(base,'chat_completion',lambda *a,**kw:'The report preserves the payment condition.')
    replay.actions=[('read_sources',{'artifact_id':None,'ranges':[{'file_id':source_id,'start':0,'end':len(raw)}],'start':0,'end':None}),
        lambda req:('create_draft',{'instructions':'Preserve the payment condition','material_ids':[outputs(req)[-1]['artifact_id']],
            'material_uses':[{'artifact_id':outputs(req)[-1]['artifact_id'],'purpose':'Factual source for the payment condition.'}]}),
        lambda req:('analyze_material',{'instructions':'Check the report','material_ids':[outputs(req)[0]['artifact_id']], 'target_ids':[outputs(req)[-1]['artifact_id']], 'domain':'general'}),
        ('revise_draft',{'instructions':'Clarify that acceptance must be documented.', 'material_ids':[],
            'target':'working_draft','revision_mode':'general_revision'}),
        ('read_sources',{'artifact_id':'working_draft','ranges':[],'start':0,'end':None}),
        lambda req:complete('Report ready','working_draft') if 'documented acceptance' in outputs(req)[-1]['text'] else pytest.fail('Controller has not inspected the current result') ]
    replay.submit('Draft the order report',promptAttachments=[{'file_id':source_id}]);replay.wait('completed')
    restored=replay.history();assert '$240' in restored['document']['markdown']
    assert 'Payment requires documented acceptance.' in restored['document']['markdown']
    with replay.app.app_context():
        assert AgentArtifact.query.filter_by(kind='analysis').count()==1
        candidates=AgentArtifact.query.filter_by(kind='draft').all()
        assert len(candidates)==2
        assert any(json.loads(candidate.content_json).get('editing_method')=='patch' for candidate in candidates)
    revision=restored['document']['revision_id']
    download=replay.client.post('/api/workspace/documents/'+restored['document_id']+'/revisions/'+revision+'/download',json={'format':'docx'})
    assert download.status_code==200 and download.data.startswith(b'PK')
    download.close()

def test_real_queue_web_research_is_saved_without_a_legal_record(replay,monkeypatch):
    monkeypatch.setattr(base,'web_search_completion',lambda *a,**kw:('Replay synthesis',{'sources':[{'url':'https://example.org/replay','title':'Replay source'}]}))
    replay.actions=[('web_search',{'query':'Current document work practices'}),complete('Research saved')]
    replay.submit('Research general document practices');replay.wait('completed')
    with replay.app.app_context():
        assert AgentArtifact.query.filter_by(kind='web_search').count()==1
        assert AgentArtifact.query.filter_by(kind='authority_research').count()==0


def test_real_queue_optional_legal_research_snapshot_is_saved(replay,monkeypatch):
    from backend.domains.legal import authority_research,authority_sources
    monkeypatch.setattr(authority_research,'_discover_mentions',lambda *a,**kw:[])
    monkeypatch.setattr(authority_sources,'lookup_citations',lambda *a,**kw:([],None))
    replay.actions=[('lookup_authorities',{'targets':[{'file_id':None,'draft_id':None,
        'text':'Research the supplied legal question','start':None,'end':None}],
        'mode':'overview','purpose':'Identify applicable sources; disclose uncertainty','research_id':None}),
        complete('Legal research saved with unresolved coverage disclosed')]
    replay.submit('Review legal authority coverage');replay.wait('completed')
    with replay.app.app_context():
        step=AgentStep.query.filter_by(name='lookup_authorities',state='ready').one()
        result=json.loads(step.result_json)
        record=db.session.get(AgentArtifact,result['research_id'])
        assert record.kind=='authority_research'
        assert json.loads(record.content_json)['purpose']=='Identify applicable sources; disclose uncertainty'


@pytest.mark.skipif(os.getenv('ZYX_PYTHON_LIVE')!='1',reason='Set ZYX_PYTHON_LIVE=1 for real generated-file delivery.')
def test_real_queue_python_file_selection_publication_and_download(replay):
    replay.actions=[('python_run',{
        'code':"from pathlib import Path\np=Path(output_dir)/'payroll.csv'\np.write_text('item,value\\novertime,455\\n')\nresult={'total':455}",
        'file_ids':[],'artifact_ids':[]}),
        lambda req:('complete_task',{'response':'The calculated file is attached.', 'candidate_id':None,
                                    'output_file_ids':[outputs(req)[-1]['files'][0]['id']]})]
    replay.submit('Calculate a synthetic total and deliver the generated CSV.')
    replay.wait('completed',timeout=45)
    first=replay.history()
    selected=first['history'][0]['metadata']['output_files']
    assert len(selected)==1 and selected[0]['filename']=='payroll.csv'
    file=selected[0]
    assert set(file)=={'file_id','execution_id','filename','file_size'}
    assert replay.progress()['value']['output_files']==selected
    assert replay.history()['history'][0]['metadata']['output_files']==selected
    url=f"/api/workspace/runs/{replay.run_id}/artifacts/{file['execution_id']}/files/{file['file_id']}"
    downloaded=replay.client.get(url)
    assert downloaded.status_code==200 and downloaded.data==b'item,value\novertime,455\n'
    downloaded.close()


@pytest.mark.skipif(os.getenv('ZYX_PYTHON_LIVE')!='1',reason='Set ZYX_PYTHON_LIVE=1 for real XLSX verification.')
def test_real_queue_rejects_uncached_output_then_delivers_exact_recalculated_file(replay):
    from openpyxl import load_workbook

    def select_uncached(req):
        file = outputs(req)[-1]['files'][0]
        replay.uncached_file_id = file['id']
        return ('complete_task', {'response': 'Workbook ready.', 'candidate_id': None,
                                 'output_file_ids': [file['id']]})

    def repair(req):
        from backend.util import workspace_store
        error = outputs(req)[-1]
        assert error['error'] and 'missing formula result' in error['message']
        assert replay.uncached_file_id in error['message']
        # The API can show the pending prompt; there must be no published turn.
        assert workspace_store.turn_for_workflow(replay.run_id) is None
        return ('python_run', {'code': "source=next(iter(input_artifacts.values()))\n"
                    "final=recalculate_workbook(source, output_dir/'schedule.xlsx')\n"
                    "result={'recalculated': True}",
                    'file_ids': [], 'artifact_ids': [replay.uncached_file_id]})

    def select_final(req):
        result = outputs(req)[-1]
        assert not result['error'], result
        return ('complete_task', {'response': 'The recalculated workbook is ready.',
            'candidate_id': None, 'output_file_ids': [result['files'][0]['id']]})

    replay.actions = [('python_run', {
        'code': "from openpyxl import Workbook\nw=Workbook()\nw.active['A1']=100\n"
                "w.active['B1']='=A1*2'\nw.save(output_dir/'schedule.xlsx')\nresult={'created': True}",
        'file_ids': [], 'artifact_ids': []}), select_uncached, repair, select_final]
    replay.submit('Create and deliver a workbook calculating twice an editable input of 100.')
    replay.wait('completed', timeout=60)
    history = replay.history()['history']
    assert len(history) == 1
    file, = history[0]['metadata']['output_files']
    assert file['filename'] == 'schedule.xlsx' and file['file_id'] != replay.uncached_file_id
    with replay.app.app_context():
        completed = AgentStep.query.filter_by(run_id=replay.run_id, name='complete_task').order_by(AgentStep.sequence).all()
        assert len(completed) == 2 and json.loads(completed[0].result_json)['error']
        report, = json.loads(completed[1].result_json)['file_verification']
        assert report['file_id'] == file['file_id'] and report['status'] == 'passed'
        assert report['counts'] == {'sheets': 1, 'formula_cells': 1,
                                    'missing_formula_results': 0, 'error_cells': 0}
    url = f"/api/workspace/runs/{replay.run_id}/artifacts/{file['execution_id']}/files/{file['file_id']}"
    downloaded = replay.client.get(url)
    assert downloaded.status_code == 200
    body = downloaded.data
    downloaded.close()
    assert hashlib.sha256(body).hexdigest() == report['sha256']
    book = load_workbook(io.BytesIO(body), data_only=True, read_only=True)
    try:
        assert book.active['B1'].value == 200
    finally:
        book.close()
    book = load_workbook(io.BytesIO(body), data_only=False, read_only=True)
    try:
        assert book.active['B1'].value == '=A1*2'
    finally:
        book.close()
    assert replay.history()['history'][0]['metadata']['output_files'] == [file]
    assert replay.progress()['value']['output_files'] == [file]


def test_real_queue_first_uploaded_edit_uses_shared_engine_then_controller_reads(replay,monkeypatch):
    raw=b'Payment requires acceptance. Keep this sentence unchanged.'
    group=replay.client.post('/api/workspace/upload-groups',json={'scope':'chat','scopeId':replay.chat,'selectionId':'shared-first-edit',
        'documents':[{'client_upload_id':'source','filename':'contract.txt','file_size':len(raw)}]})
    assert group.status_code==201
    doc=group.json['documents'][0];uid=doc['document_id']
    response=replay.client.post('/api/workspace/upload-groups/'+group.json['group_id']+'/files',
        data={'clientUploadIds':json.dumps([doc['clientUploadId']]),'files':(io.BytesIO(raw),'contract.txt')},content_type='multipart/form-data')
    assert response.status_code==202
    deadline=time.monotonic()+15
    while time.monotonic()<deadline:
        catalog=replay.client.get('/api/workspace/document-preparation',query_string={'conversation_id':replay.chat}).json
        if catalog['documents'][0]['status']=='ready':break
        time.sleep(.02)
    assert catalog['documents'][0]['status']=='ready'
    def parse(prompt,schema,**kwargs):
        if schema is agent_tasks.EditorWriteCheck:
            return schema(explicit_editor_write_requested=True, explicit_editor_change_prohibited=False, source_preservation_requested=False, reason='User requests revision.',supporting_wording='')
        assert schema is document_drafts.MarkdownRevisionResult
        payload=json.loads(prompt)
        assert payload['target_document']['markdown']==raw.decode()
        return schema(mode='patch',title=None,markdown=None,replacements=[{
            'old_text':'Payment requires acceptance.','new_text':'Payment requires written acceptance.','replace_all':False}],update_court_format=False)
    monkeypatch.setattr(base,'chat_completion_parse',parse)
    replay.actions=[('revise_draft',{'target':uid,'revision_mode':'preserve_original',
        'instructions':'Require written acceptance; keep all other text.','material_ids':[]}),
        ('read_sources',{'artifact_id':'working_draft','ranges':[],'start':0,'end':None}),
        lambda req:complete('Revised.','working_draft') if 'Keep this sentence unchanged.' in outputs(req)[-1]['text'] else pytest.fail('Missing current draft')]
    replay.submit('Require written acceptance in the uploaded draft.',promptAttachments=[{'file_id':uid}]);replay.wait('completed')
    assert replay.history()['document']['markdown']=='Payment requires written acceptance. Keep this sentence unchanged.'
    with replay.app.app_context():
        from backend.models import UploadedFiles
        assert AgentArtifact.query.filter_by(kind='draft').count()==1
        assert UploadedFiles.query.filter_by(unique_id=uid).one().content==raw.decode()


@pytest.mark.parametrize('domain,assignment,source,fault,correction,unchanged', [
    pytest.param(
        'general', 'Publish the incident report from the supplied timeline.',
        'At 09:42 the on-call engineer started rollback. Recovery was confirmed at 09:58. '
        'The incident commander coordinated updates.',
        'Rollback completed at 09:42.',
        'Rollback started at 09:42. Recovery was confirmed at 09:58.',
        'The incident commander coordinated updates.', id='incident-report'),
    pytest.param(
        'legal', 'Publish a draft addressing notice after the March 4 withdrawal motion. '
        'Keep the separate request for monetary relief unchanged.',
        'Rule 5(b): Serve appearing counsel unless the court orders personal service. '
        'Rule 90(b): Counsel may withdraw only by court order. The record contains the March 4 motion only.',
        'Counsel withdrew upon filing the March 4 motion.',
        'The March 4 motion does not establish withdrawal. Serve appearing counsel unless the court orders personal service.',
        'The separate request for monetary relief remains unchanged.', id='umi-notice'),
])
def test_real_queue_saved_draft_review_repairs_source_error(
        replay, monkeypatch, domain, assignment, source, fault, correction, unchanged):
    replay.app.config['WORKSPACE_SAVED_DRAFT_REVIEW'] = True
    raw = source.encode()
    group = replay.client.post('/api/workspace/upload-groups', json={
        'scope': 'chat', 'scopeId': replay.chat, 'selectionId': 'saved-draft-review',
        'documents': [{'client_upload_id': 'evidence', 'filename': 'evidence.txt', 'file_size': len(raw)}],
    })
    assert group.status_code == 201
    entry, = group.json['documents']
    file_id = entry['document_id']
    upload = replay.client.post('/api/workspace/upload-groups/' + group.json['group_id'] + '/files', data={
        'clientUploadIds': json.dumps([entry['clientUploadId']]), 'files': (io.BytesIO(raw), 'evidence.txt'),
    }, content_type='multipart/form-data')
    assert upload.status_code == 202
    deadline = time.monotonic() + 15
    while True:
        catalogue = replay.client.get('/api/workspace/document-preparation',
                                      query_string={'conversation_id': replay.chat}).json
        document, = catalogue['documents']
        if document['status'] == 'ready':
            break
        assert time.monotonic() < deadline, catalogue
        time.sleep(.02)

    initial = f'# Draft\n\n{fault}\n\n{unchanged}'
    final = initial.replace(fault, correction)
    references, checked = {}, []

    def parse(prompt, schema, **kwargs):
        if schema is agent_tasks.EditorWriteCheck:
            return schema(explicit_editor_write_requested=True, explicit_editor_change_prohibited=False,
                          source_preservation_requested=False, reason='User requests publication.', supporting_wording='')
        if schema is document_drafts.MarkdownDraftResult:
            assert source in prompt
            return schema(title='Draft', markdown=initial, update_court_format=False)
        if schema is document_drafts.MarkdownRevisionResult:
            assert json.loads(prompt)['target_document']['markdown'] == initial
            return schema(mode='patch', title=None, markdown=None, update_court_format=False,
                          replacements=[{'old_text': fault, 'new_text': correction}])
        evidence = json.loads(prompt.rsplit('Original evidence:\n', 1)[1])
        original, = [item for item in evidence if source in item['text']]
        previous = references.get('finding')
        excerpt = correction if previous else fault
        assert excerpt in prompt
        checked.append(excerpt)
        return schema.model_validate({'delivery': 'draft', 'summary': 'Compared the draft against the original source.',
            'findings': [{'previous_finding_id': previous, 'issue': 'Timing and effect of the event',
                'draft_excerpt': excerpt, 'evidence_ids': [original['artifact_id']],
                'outcome': 'supported' if previous else 'needs_revision',
                'explanation': 'The corrected text matches the record.' if previous else 'The record supports a narrower statement.',
                'missing_evidence': None}]})

    def draft_request(request):
        references['source'] = outputs(request)[-1]['artifact_id']
        return 'create_draft', {'instructions': assignment, 'material_ids': [references['source']], 'domain': domain}

    def review_request():
        return 'analyze_material', {'mode': 'saved_draft_review', 'target_ids': ['working_draft'],
                                   'material_ids': [], 'instructions': 'Review the current draft.', 'domain': domain}

    def publish_request(review_id):
        return 'complete_task', {'response': 'Draft saved in Output.', 'candidate_id': 'working_draft',
                                 'draft_review_id': review_id}

    def after_missing_review(request):
        assert outputs(request)[-1]['code'] == 'missing_draft_review'
        return review_request()

    def after_first_review(request):
        review = outputs(request)[-1]
        references['first_review'] = review['artifact_id']
        references['finding'] = review['findings'][0]['finding_id']
        return publish_request(references['first_review'])

    def revise(request):
        assert outputs(request)[-1]['code'] == 'draft_review_needs_revision'
        return 'revise_draft', {'target': 'working_draft', 'revision_mode': 'general_revision',
                              'instructions': 'Patch the finding and preserve the unrelated paragraph.',
                              'material_ids': [references['source']], 'domain': domain}

    def after_stale_review(request):
        assert outputs(request)[-1]['code'] == 'stale_draft_review'
        return review_request()

    monkeypatch.setattr(base, 'chat_completion_parse', parse)
    replay.actions = [
        ('read_sources', {'artifact_id': None, 'ranges': [{'file_id': file_id, 'start': 0, 'end': len(source)}],
                          'start': 0, 'end': None}),
        draft_request,
        publish_request(None),
        after_missing_review,
        after_first_review,
        revise,
        lambda request: publish_request(references['first_review']),
        after_stale_review,
        lambda request: publish_request(outputs(request)[-1]['artifact_id']),
    ]
    start = time.perf_counter()
    replay.submit(assignment, promptAttachments=[{'file_id': file_id}])
    replay.wait('completed')
    replay.timings['saved_draft_review_seconds'] = round(time.perf_counter() - start, 3)
    replay.timings['saved_draft_review_calls'] = len(checked)
    assert checked == [fault, correction]
    history = replay.history()
    assert history['document']['markdown'] == final
    assert len(history['history']) == 1
    with replay.app.app_context():
        result = json.loads(db.session.get(WorkspaceRun, replay.run_id).result_json)
        assert result['draft_review']['candidate_id'] == history['document']['revision_id']


def test_real_queue_research_follow_up_checks_a_nonlegal_correction(replay):
    from markdown_it import MarkdownIt
    from tests.test_research_follow_up import INITIAL_TIMELINE, CORRECTED_TIMELINE, CORRECTED_FINDING

    replay.app.config['WORKSPACE_RESEARCH_FOLLOW_UP'] = True
    timeline = f'{INITIAL_TIMELINE}\n\n{CORRECTED_TIMELINE}'
    content = timeline.encode()
    group = replay.client.post('/api/workspace/upload-groups', json={
        'scope': 'chat', 'scopeId': replay.chat, 'selectionId': 'incident-follow-up',
        'documents': [{'client_upload_id': 'timeline', 'filename': 'timeline.txt', 'file_size': len(content)}],
    })
    assert group.status_code == 201
    entry, = group.json['documents']
    file_id = entry['document_id']
    upload = replay.client.post('/api/workspace/upload-groups/' + group.json['group_id'] + '/files', data={
        'clientUploadIds': json.dumps(['timeline']), 'files': (io.BytesIO(content), 'timeline.txt'),
    }, content_type='multipart/form-data')
    assert upload.status_code == 202
    deadline = time.monotonic() + 15
    while True:
        catalogue = replay.client.get('/api/workspace/document-preparation',
                                      query_string={'conversation_id': replay.chat}).json
        document, = catalogue['documents']
        if document['status'] == 'ready':
            break
        assert time.monotonic() < deadline, catalogue
        time.sleep(.02)

    saved = {}

    def read(start, end):
        return 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
                                'ranges': [{'file_id': file_id, 'start': start, 'end': end}]}

    def ask_after_read(request):
        original = outputs(request)[-1]
        assert INITIAL_TIMELINE in original['text']
        return 'save_research_follow_up', {'action': 'open', 'question': 'When was recovery confirmed?',
            'consequence': 'Correct the incident timeline.', 'origin_artifact_id': original['artifact_id']}

    def read_correction(request):
        blocked = outputs(request)[-1]
        assert blocked['code'] == 'research_follow_up_pending'
        question, = blocked['pending_research_questions']
        saved['question_id'] = question['question_id']
        return read(len(INITIAL_TIMELINE) + 2, len(timeline))

    def attach_correction(request):
        original = outputs(request)[-1]
        assert CORRECTED_TIMELINE in original['text']
        saved['source'] = original['artifact_id']
        return 'save_research_follow_up', {'action': 'attach', 'question_id': saved['question_id'],
                                          'source_artifact_id': saved['source']}

    def record_answer(request):
        assert not outputs(request)[-1].get('error')
        return 'save_research_follow_up', {'action': 'resolve', 'question_id': saved['question_id'],
            'outcome': 'answered', 'finding': CORRECTED_FINDING, 'evidence_artifact_id': saved['source'],
            'quote': 'Recovery was confirmed at 09:58.'}

    replay.actions = [read(0, len(INITIAL_TIMELINE)), ask_after_read,
                      complete('Recovery was confirmed at 09:42.'), read_correction, attach_correction,
                      record_answer, complete('Reviewed the recovery time.')]
    started = time.perf_counter()
    replay.submit('Review the incident timeline and confirm when recovery ended.', promptAttachments=[{'file_id': file_id}])
    replay.wait('completed')
    replay.timings['research_follow_up_seconds'] = round(time.perf_counter() - started, 3)
    replay.timings['research_follow_up_source_reads'] = 2
    history = replay.history()['history']
    assert len(history) == 1
    rendered = MarkdownIt().render(history[0]['response'])
    assert CORRECTED_FINDING in rendered
    assert 'Recovery was confirmed at 09:42.' not in rendered
    assert 'timeline.txt' in history[0]['response']
    assert replay.calls == len(replay.actions)


def test_real_queue_research_follow_up_detects_unregistered_later_docket_lead(replay, monkeypatch):
    from backend.domains.legal import authority_research, authority_sources
    from tests.test_research_follow_up import (AUDIT, CORRECTED_DISPOSITION, JULY_COPY, JULY_TEXT, JULY_URL,
                                              LATER_ORDER, LATER_TEXT, UNRELATED)

    replay.app.config['WORKSPACE_RESEARCH_FOLLOW_UP'] = True
    monkeypatch.setattr(authority_research, '_discover_mentions', lambda *args, **kwargs: [])
    monkeypatch.setattr(authority_sources, 'lookup_citations', lambda *args, **kwargs: ([], None))
    monkeypatch.setattr(base, 'web_search_completion', lambda *args, **kwargs: (
        'The July ruling concerns a stay pending appeal.',
        {'sources': [{'url': url} for url in (JULY_URL, JULY_COPY, LATER_ORDER, UNRELATED)],
         'annotations': [{'url': JULY_URL, 'title': 'July stay ruling'}]}))
    fetched, saved = [], {}

    def fetch(source, **kwargs):
        url = source['url']
        assert url in (JULY_URL, LATER_ORDER)
        fetched.append(url)
        return {'status': 'read', 'text': JULY_TEXT if url == JULY_URL else LATER_TEXT, 'url': url}

    monkeypatch.setattr(authority_sources, 'fetch_source', fetch)

    def find_rulings(request):
        return 'search_legal_sources', {'research_id': outputs(request)[-1]['research_id'], 'authority_ids': [],
                                        'query': 'Find the rulings on the appeal.', 'provider': 'web'}

    def read(source):
        return 'read_authority', {'research_id': source['research_id'], 'source_id': source['source_id'],
                                  'query': None, 'opinion_id': None, 'start': 0}

    def read_july(request):
        sources = {source['url']: source for source in outputs(request)[-1]['sources']}
        saved['later'] = sources[LATER_ORDER]
        assert not saved['later'].get('date')
        return read(sources[JULY_URL])

    def read_later(request):
        rejection = outputs(request)[-1]
        assert rejection['code'] == 'research_follow_up_pending'
        question, = rejection['pending_research_questions']
        assert LATER_ORDER in json.dumps(question)
        assert UNRELATED not in json.dumps(question)
        saved['question_id'] = question['question_id']
        return read(saved['later'])

    def record_answer(request):
        passage = outputs(request)[-1]
        assert passage['text'] == LATER_TEXT
        return 'save_research_follow_up', {'action': 'resolve', 'question_id': saved['question_id'],
            'outcome': 'answered', 'finding': CORRECTED_DISPOSITION, 'evidence_artifact_id': passage['passage_artifact_id'],
            'quote': 'The Court dismisses Camshaft’s contempt appeal.'}

    premature_reply = 'The July ruling denied the stay pending appeal. Later history is unverified.'
    replay.actions = [('lookup_courtlistener_citations', AUDIT), find_rulings, read_july,
                      complete(premature_reply), read_later, record_answer, complete('Reviewed the appellate history.')]
    started = time.perf_counter()
    replay.submit('Review the cited appellate history and correct the asserted disposition.')
    replay.wait('completed')
    replay.timings['research_follow_up_seconds'] = round(time.perf_counter() - started, 3)
    replay.timings['research_follow_up_source_reads'] = len(fetched)
    assert fetched == [JULY_URL, LATER_ORDER]
    history = replay.history()['history']
    assert len(history) == 1
    assert CORRECTED_DISPOSITION in history[0]['response']
    assert premature_reply not in history[0]['response']
    assert LATER_ORDER in history[0]['response']


@pytest.mark.parametrize('domain', ['general', 'legal'], ids=['incident-coverage', 'uncited-service-rule'])
def test_real_queue_gap_plan_checks_material_omission_before_publication(replay, domain):
    from tests.test_gap_plan import plan_arguments

    replay.app.config['WORKSPACE_GAP_PLAN'] = True
    replay.app.config['WORKSPACE_RESEARCH_FOLLOW_UP'] = True
    if domain == 'legal':
        assignment = 'Assess the motion for default judgment and identify what the supplied rules require.'
        initial = 'The motion requests default judgment and states that written notice was served on the company.'
        original = 'Service on a represented party shall be made upon its attorney unless the court orders personal service.'
        question = 'Who must receive notice while the company has counsel of record?'
        consequence = 'Notice compliance affects whether the requested default judgment can proceed.'
        finding = 'Confirm counsel of record and service on counsel before relying on notice compliance.'
        filename = 'motion-and-rules.txt'
    else:
        assignment = 'Review the incident report and decide whether the evidence establishes recovery for all regions.'
        initial = 'The report states that recovery was complete at 09:58 based on the north-region monitor.'
        original = 'The south-region monitor remained unavailable until 10:17. The north-region recovery did not establish recovery for every region.'
        question = 'Does the recovery observation cover every affected region?'
        consequence = 'The final recovery conclusion depends on the scope of the observed monitoring evidence.'
        finding = 'Qualify the 09:58 recovery time as north-region recovery and report the later south-region observation.'
        filename = 'incident-monitoring.txt'
    text = f'{initial}\n\n{original}'
    payload = text.encode()
    group = replay.client.post('/api/workspace/upload-groups', json={
        'scope': 'chat', 'scopeId': replay.chat, 'selectionId': f'{domain}-gap-plan',
        'documents': [{'client_upload_id': 'source', 'filename': filename, 'file_size': len(payload)}],
    })
    assert group.status_code == 201
    file_id = group.json['documents'][0]['document_id']
    uploaded = replay.client.post('/api/workspace/upload-groups/' + group.json['group_id'] + '/files', data={
        'clientUploadIds': json.dumps(['source']), 'files': (io.BytesIO(payload), filename),
    }, content_type='multipart/form-data')
    assert uploaded.status_code == 202
    deadline = time.monotonic() + 15
    while True:
        documents = replay.client.get('/api/workspace/document-preparation',
            query_string={'conversation_id': replay.chat}).json['documents']
        if documents and documents[0]['status'] == 'ready':
            break
        assert time.monotonic() < deadline, documents
        time.sleep(.02)

    saved = {}

    def read(start, end):
        return 'read_sources', {'artifact_id': None, 'start': 0, 'end': None,
                                'ranges': [{'file_id': file_id, 'start': start, 'end': end}]}

    def plan_after_orientation(request):
        assert initial in outputs(request)[-1]['text']
        return 'save_gap_plan', plan_arguments(domain=domain, gaps=[{
            'gap_id': None, 'question': question, 'consequence': consequence,
            'category': 'Missing prerequisite' if domain == 'legal' else 'Missing evidence coverage',
            'next_action': 'Read the remaining original source passage.', 'material': True, 'exclusion_reason': None,
        }])

    def premature_completion(request):
        result = outputs(request)[-1]
        assert not result.get('error'), result
        issue, = result['plan']['gaps']
        saved['question_id'] = issue['question_id']
        return complete('The initial statement establishes the requested conclusion.')

    def read_missing_evidence(request):
        assert outputs(request)[-1].get('error')
        return read(len(initial) + 2, len(text))

    def resolve(request):
        result = outputs(request)[-1]
        assert original in result['text']
        return 'save_research_follow_up', {'action': 'resolve', 'question_id': saved['question_id'],
            'outcome': 'answered', 'finding': finding, 'evidence_artifact_id': result['artifact_id'], 'quote': original}

    replay.actions = [read(0, len(initial)), plan_after_orientation, premature_completion,
                      read_missing_evidence, resolve, complete(finding)]
    started = time.perf_counter()
    replay.submit(assignment, promptAttachments=[{'file_id': file_id}])
    replay.wait('completed')
    replay.timings['gap_plan_seconds'] = round(time.perf_counter() - started, 3)
    replay.timings['gap_plan_original_reads'] = 2
    history = replay.history()['history']
    assert len(history) == 1
    assert finding in history[0]['response']
    assert filename in history[0]['response']
    assert 'The initial statement establishes the requested conclusion.' not in history[0]['response']
    assert replay.calls == 6
