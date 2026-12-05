// Thin fetch wrapper. URLs are relative so the UI works both on its own subdomain and under a
// path prefix behind the reverse proxy. Errors carry the server's error code, never text.

export class ApiError extends Error {
  constructor(code, status) {
    super(code);
    this.code = code;
    this.status = status;
  }
}

export async function api(path, { method = 'GET', json, body, headers = {} } = {}) {
  const init = { method, headers: { ...headers }, credentials: 'same-origin' };
  if (json !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(json);
  } else if (body !== undefined) {
    init.body = body;
  }
  let r;
  try {
    r = await fetch(`api/${path}`, init);
  } catch {
    throw new ApiError('network', 0);
  }
  let data = null;
  try { data = await r.json(); } catch { /* empty or non-JSON body */ }
  if (!r.ok) throw new ApiError(data?.error ?? 'unknown', r.status);
  return data;
}

/** Columnar view of /points: { t: [...], lat: [...], ... } */
export function columns(points) {
  const out = {};
  points.fields.forEach((f, i) => { out[f] = points.rows.map((r) => r[i]); });
  out.length = points.rows.length;
  return out;
}

/** POST a file with upload progress (fetch has none): `onProgress(fraction)` as bytes go out. */
export function upload(path, file, headers, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `api/${path}`);
    xhr.withCredentials = true;
    for (const [k, v] of Object.entries(headers)) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onerror = () => reject(new ApiError('network', 0));
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch { /* empty or non-JSON body */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new ApiError(data?.error ?? 'unknown', xhr.status));
    };
    xhr.send(file);
  });
}
