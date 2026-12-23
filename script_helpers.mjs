// These functions run inside the script guest. The server carries out every call.
// Each one is copied into the guest as source text, so it may not use anything outside its own body.

export function createScriptFiles(send) {
  const digits = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  function encode(bytes) {
    if (!(bytes instanceof Uint8Array)) {
      if (bytes instanceof ArrayBuffer || Array.isArray(bytes)) bytes = new Uint8Array(bytes);
      else throw TypeError("Expected bytes as a Uint8Array");
    }
    let output = "";
    for (let index = 0; index < bytes.length; index += 3) {
      const a = bytes[index], b = bytes[index + 1], c = bytes[index + 2];
      output += digits[a >> 2] + digits[(a & 3) << 4 | (b ?? 0) >> 4]
        + (b === undefined ? "=" : digits[(b & 15) << 2 | (c ?? 0) >> 6])
        + (c === undefined ? "=" : digits[c & 63]);
    }
    return output;
  }
  function decode(text) {
    const clean = text.replace(/=+$/, "");
    const bytes = new Uint8Array(Math.floor(clean.length * 3 / 4));
    let bits = 0, held = 0, at = 0;
    for (const digit of clean) {
      held = held << 6 | digits.indexOf(digit);
      bits += 6;
      if (bits >= 8) {
        bits -= 8;
        bytes[at++] = held >> bits & 255;
      }
    }
    return bytes;
  }
  const call = (operation, fields) => send("files", {operation, ...fields});
  return Object.freeze({
    read_text: path => call("read_text", {path}),
    write_text: (path, text) => { call("write_text", {path, text: String(text)}); },
    read_bytes: path => decode(call("read_bytes", {path})),
    write_bytes: (path, bytes) => { call("write_bytes", {path, bytes: encode(bytes)}); },
    exists: path => call("exists", {path}),
    info: path => call("info", {path}),
    list: (folder, options = {}) => call("list", {
      path: folder, recursive: options.recursive === true, pattern: options.pattern ?? "*"}),
    copy: (from, to, options = {}) => { call("copy", {path: from, to, overwrite: options.overwrite === true}); },
    move: (from, to, options = {}) => { call("move", {path: from, to, overwrite: options.overwrite === true}); },
    remove: (path, options = {}) => call("remove", {path, recursive: options.recursive === true}),
    make_folder: path => { call("make_folder", {path}); }
  });
}

export function createScriptHttp(send) {
  function request(options) {
    if (options === null || typeof options !== "object") throw TypeError("Expected request options");
    const headers = {};
    for (const [name, value] of Object.entries(options.headers ?? {})) headers[String(name).toLowerCase()] = String(value);
    let body = options.body;
    if (body !== undefined && body !== null && typeof body !== "string") {
      body = JSON.stringify(body);
      if (!("content-type" in headers)) headers["content-type"] = "application/json";
    }
    const reply = send("http", {
      method: String(options.method ?? "GET").toUpperCase(), url: String(options.url), headers, body: body ?? null});
    const received = {};
    for (const [name, value] of reply.headers) {
      const key = name.toLowerCase();
      received[key] = key in received ? received[key] + ", " + value : value;
    }
    return Object.freeze({
      status: reply.status, ok: reply.status >= 200 && reply.status < 300,
      headers: Object.freeze(received), text: reply.text, json: () => JSON.parse(reply.text)});
  }
  return Object.freeze({
    request,
    get: (url, options = {}) => request({...options, method: "GET", url}),
    post: (url, options = {}) => request({...options, method: "POST", url})
  });
}

export function createScriptNotify(send, logger) {
  const levels = {info: 0, success: 1, warning: 2, error: 3};
  return function notify(title, message = null, level = "info") {
    if (!(level in levels)) throw TypeError("Expected a level of info, success, warning or error");
    title = title == null ? "" : String(title);
    message = message == null || !String(message).trim() ? null : String(message);
    if (!title.trim()) logger.warn("Notification not sent, no title given");
    else if (send) send("notify", {severity: levels[level], title, message});
    else logger.warn("Notifications are not available, notification not sent: " + title);
  };
}
