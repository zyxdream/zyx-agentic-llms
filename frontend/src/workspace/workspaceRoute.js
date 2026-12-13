// Pure helpers for the Workspace URL contract.
//
// URL paths carry resource identity only:
//   /projects/:pid
//   /projects/:pid/conversations/:cid
//
// Presentation state (sidebar, panel tabs, model choice) stays in
// sessionStorage. Every helper takes an optional basePath so a deployment can
// be served under a subpath without hardcoding a host.

export function normalizeBase(basePath = '/') {
  let value = String(basePath || '').split(/[?#]/)[0].trim();
  if (!value || value === '/') return '';
  if (!value.startsWith('/')) value = `/${value}`;
  return value.replace(/\/+$/, '');
}

export function rootPath(basePath = '/') {
  return `${normalizeBase(basePath)}/`;
}

function decodeSegment(segment) {
  try {
    return decodeURIComponent(segment);
  } catch {
    return null;
  }
}

function stripBase(pathname, basePath) {
  const base = normalizeBase(basePath);
  let path = String(pathname || '/');
  if (base) {
    if (path !== base && !path.startsWith(`${base}/`)) return null;
    path = path.slice(base.length) || '/';
  }
  return path;
}

export function routeFromPath(pathname, basePath = '/') {
  const path = stripBase(pathname, basePath);
  if (path === null) return {kind: 'unknown', raw: String(pathname || '')};
  const normalized = path.split(/[?#]/)[0].replace(/\/{2,}/g, '/');
  const segments = normalized.split('/').filter(Boolean);
  if (segments.length === 0) return {kind: 'root'};
  if (segments[0] !== 'projects') return {kind: 'unknown', raw: String(pathname || '')};
  if (segments.length === 2) {
    const projectId = decodeSegment(segments[1]);
    if (projectId === null || projectId === '') return {kind: 'unknown', raw: String(pathname || '')};
    return {kind: 'project', projectId};
  }
  if (segments.length === 4 && segments[2] === 'conversations') {
    const projectId = decodeSegment(segments[1]);
    const conversationId = decodeSegment(segments[3]);
    if (projectId === null || projectId === '' || conversationId === null || conversationId === '') {
      return {kind: 'unknown', raw: String(pathname || '')};
    }
    return {kind: 'conversation', projectId, conversationId};
  }
  return {kind: 'unknown', raw: String(pathname || '')};
}

export function routePath({projectId, conversationId = ''} = {}, basePath = '/') {
  const base = normalizeBase(basePath);
  if (projectId === undefined || projectId === null || String(projectId) === '') return rootPath(basePath);
  let path = `${base}/projects/${encodeURIComponent(String(projectId))}`;
  if (conversationId !== undefined && conversationId !== null && String(conversationId) !== '') {
    path += `/conversations/${encodeURIComponent(String(conversationId))}`;
  }
  return path;
}

export function pathForRoute(route, basePath = '/') {
  if (!route || route.kind === 'root') return rootPath(basePath);
  if (route.kind === 'project') return routePath({projectId: route.projectId}, basePath);
  if (route.kind === 'conversation') {
    return routePath({projectId: route.projectId, conversationId: route.conversationId}, basePath);
  }
  return route?.raw || rootPath(basePath);
}

export function sameRoute(a, b) {
  if (!a || !b || a.kind !== b.kind) return false;
  if (a.kind === 'root') return true;
  if (a.kind === 'project') return String(a.projectId) === String(b.projectId);
  if (a.kind === 'conversation') {
    return String(a.projectId) === String(b.projectId)
      && String(a.conversationId) === String(b.conversationId);
  }
  if (a.kind === 'unknown') return String(a.raw) === String(b.raw);
  return false;
}
