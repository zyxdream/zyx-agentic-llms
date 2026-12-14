import {
  normalizeBase,
  pathForRoute,
  rootPath,
  routeFromPath,
  routePath,
  sameRoute,
} from './workspaceRoute';

test('normalizes root and subpath bases', () => {
  expect(normalizeBase('/')).toBe('');
  expect(normalizeBase('')).toBe('');
  expect(normalizeBase('/workspace')).toBe('/workspace');
  expect(normalizeBase('/workspace/')).toBe('/workspace');
  expect(normalizeBase('workspace/')).toBe('/workspace');
  expect(normalizeBase('/workspace/?x=1')).toBe('/workspace');
});

test('builds and parses root routes', () => {
  expect(rootPath()).toBe('/');
  expect(rootPath('/workspace')).toBe('/workspace/');
  expect(routeFromPath('/')).toEqual({kind: 'root'});
  expect(routeFromPath('/workspace/', '/workspace')).toEqual({kind: 'root'});
  expect(routeFromPath('/workspace', '/workspace')).toEqual({kind: 'root'});
});

test('builds and parses project routes', () => {
  expect(routePath({projectId: 2})).toBe('/projects/2');
  expect(routePath({projectId: 'p 2'})).toBe('/projects/p%202');
  expect(routeFromPath('/projects/2')).toEqual({kind: 'project', projectId: '2'});
  expect(routeFromPath('/projects/p%202')).toEqual({kind: 'project', projectId: 'p 2'});
});

test('builds and parses conversation routes', () => {
  expect(routePath({projectId: '2', conversationId: 'c'})).toBe('/projects/2/conversations/c');
  expect(routeFromPath('/projects/2/conversations/c')).toEqual({
    kind: 'conversation', projectId: '2', conversationId: 'c',
  });
});

test('round-trips ids through the path helpers', () => {
  const route = {kind: 'conversation', projectId: 'project/one', conversationId: 'chat ? two'};
  const path = pathForRoute(route);
  expect(path).toBe('/projects/project%2Fone/conversations/chat%20%3F%20two');
  expect(routeFromPath(path)).toEqual(route);
});

test('normalizes trailing and duplicate slashes', () => {
  expect(routeFromPath('/projects/2/')).toEqual({kind: 'project', projectId: '2'});
  expect(routeFromPath('//projects//2//conversations//c//')).toEqual({
    kind: 'conversation', projectId: '2', conversationId: 'c',
  });
});

test('rejects unknown and malformed paths', () => {
  expect(routeFromPath('/nope')).toMatchObject({kind: 'unknown'});
  expect(routeFromPath('/projects')).toMatchObject({kind: 'unknown'});
  expect(routeFromPath('/projects/2/other/c')).toMatchObject({kind: 'unknown'});
  expect(routeFromPath('/projects/%E0%A4%A')).toMatchObject({kind: 'unknown'});
  expect(routeFromPath('/not-the-base/projects/2', '/workspace')).toMatchObject({kind: 'unknown'});
});

test('applies a subpath base when building and parsing', () => {
  expect(routePath({projectId: 2, conversationId: 'c'}, '/workspace/'))
    .toBe('/workspace/projects/2/conversations/c');
  expect(routeFromPath('/workspace/projects/2/conversations/c', '/workspace/'))
    .toEqual({kind: 'conversation', projectId: '2', conversationId: 'c'});
  expect(routeFromPath('/workspace/projects/2', '/workspace/'))
    .toEqual({kind: 'project', projectId: '2'});
  expect(pathForRoute({kind: 'root'}, '/workspace')).toBe('/workspace/');
});

test('compares routes by kind and string ids', () => {
  expect(sameRoute({kind: 'root'}, {kind: 'root'})).toBe(true);
  expect(sameRoute({kind: 'project', projectId: '2'}, {kind: 'project', projectId: 2})).toBe(true);
  expect(sameRoute(
    {kind: 'conversation', projectId: '2', conversationId: 'c'},
    {kind: 'conversation', projectId: 2, conversationId: 'c'},
  )).toBe(true);
  expect(sameRoute(
    {kind: 'conversation', projectId: '2', conversationId: 'c'},
    {kind: 'conversation', projectId: '3', conversationId: 'c'},
  )).toBe(false);
  expect(sameRoute({kind: 'project', projectId: '2'}, {kind: 'root'})).toBe(false);
  expect(sameRoute({kind: 'unknown', raw: '/a'}, {kind: 'unknown', raw: '/a'})).toBe(true);
  expect(sameRoute(null, {kind: 'root'})).toBe(false);
});
