/* Run the existing driver unchanged; exposure accounting never controls it. */
const path = require('path');
const { spawnSync } = require('child_process');
const ROOT = path.resolve(__dirname, '../../..');
function run(args, spawn = spawnSync) {
  if (!args[0]) throw Error('Supply a prepared document-reading run directory.');
  const directory = path.resolve(args[0]);
  const options = { stdio: 'inherit' };
  const python = path.join(ROOT, '.venv/bin/python');
  const validate = spawn(python, [path.join(__dirname, 'prepare.py'), '--validate-run', directory], options);
  if (validate.status !== 0) return validate.status || 1;
  const driver = spawn(process.execPath,
    [path.join(__dirname, '../model-benchmark/browser.cjs'), directory, ...args.slice(1)], options);
  let collection = { status: 0 };
  if (args[1] === 'run') {
    // The child may fail/cancel/clarify. Collect what actually happened without
    // resubmission, exposure-triggered cancellation or automatic answers.
    collection = spawn(python, [path.join(__dirname, 'collect.py'), directory], options);
  }
  if (driver.status !== 0) return driver.status || 1;
  return collection.status === 0 ? 0 : (collection.status || 1);
}
module.exports = { run };
if (require.main === module) {
  try { process.exitCode = run(process.argv.slice(2)); }
  catch (error) { console.error(error.message); process.exitCode = 1; }
}
