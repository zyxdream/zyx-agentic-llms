// Test-only entry point: production index.js and local authentication are never changed.
const path = require('path'),
  fs = require('fs'),
  webpack = require('webpack'),
  express = require('express');
const frontend = path.resolve(__dirname, '..'),
  root = path.resolve(frontend, '..');
process.env.NODE_ENV = 'test';
const configuredBase = process.env.WORKSPACE_BASE_PATH || '/';
const basePath = configuredBase === '/' ? '/' : `/${configuredBase.replace(/^\/+|\/+$/g, '')}/`;
const compiler = webpack({
  mode: 'development',
  devtool: false,
  context: frontend,
  entry: path.join(root, 'tests/e2e/browser/entry.jsx'),
  output: {
    path: path.join(root, 'artifacts/workspace-replay/bundle'),
    filename: 'replay.js',
    publicPath: basePath
  },
  resolve: {
    extensions: ['.js', '.jsx', '.json'],
    modules: [path.join(frontend, 'node_modules'), 'node_modules']
  },
  resolveLoader: {
    modules: [path.join(frontend, 'node_modules'), 'node_modules']
  },
  module: {
    rules: [{
      test: /\.[jt]sx?$/,
      exclude: /node_modules/,
      use: {
        loader: 'babel-loader',
        options: {
          babelrc: false,
          configFile: false,
          presets: [[require.resolve('@babel/preset-react'), {
            runtime: 'automatic'
          }]]
        }
      }
    }, {
      test: /\.css$/,
      use: ['style-loader', 'css-loader']
    }]
  },
  plugins: [new webpack.DefinePlugin({
    'process.env.NODE_ENV': JSON.stringify('test'),
    'process.env.WORKSPACE_BASE_PATH': JSON.stringify(basePath)
  }), new webpack.NormalModuleReplacementPlugin(/[/\\]auth[/\\]useSetHeaders(?:\.js)?$/, r => {
    r.request = path.join(root, 'tests/e2e/browser/auth-boundary.js');
  }), new webpack.NormalModuleReplacementPlugin(/[/\\]Constants(?:\.js)?$/, r => {
    r.request = path.join(root, 'tests/e2e/browser/constants.js');
  })],
  stats: 'errors-warnings'
});
const app = express();
app.use(require('webpack-dev-middleware')(compiler, {
  stats: 'errors-warnings'
}));
const shell = `<!doctype html><html><head><title>Workspace replay</title></head><body><div id="root"></div><script src="${basePath}replay.js"></script></body></html>`;
// Serve the app shell for deep links and reloads. API calls are handled by the
// Playwright route mock; static assets are served by webpack-dev-middleware.
app.get('*', (req, res) => {
  if (req.path.startsWith('/api/')) return res.status(404).json({msg: 'Not found'});
  if (req.path.endsWith('/replay.js')) return res.status(404).end();
  if (basePath !== '/') {
    const prefix = basePath.slice(0, -1);
    if (req.path !== prefix && !req.path.startsWith(basePath)) return res.status(404).end();
  }
  return res.type('html').send(shell);
});
const server = app.listen(Number(process.env.WORKSPACE_REPLAY_PORT || 39240), '127.0.0.1', () => console.log('Workspace replay server listening'));
function stop() {
  server.close();
  compiler.close(() => process.exit());
}
process.on('SIGTERM', stop);
process.on('SIGINT', stop);
