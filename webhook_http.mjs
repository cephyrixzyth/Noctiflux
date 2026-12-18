// This function is evaluated inside the QuickJS guest with a controlled request callback.
export function createWebhookHttp(send, task) {
  const defaults = new Map();
  const contentFields = new Set(["allow", "expires", "last-modified"]);
  const contentHeader = name => name.startsWith("content-") || contentFields.has(name);
  const base64Digits = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

  function headers(values) {
    const key = name => String(name).toLowerCase();
    return {
      Add(name, value) {
        name = key(name);
        if (!/^[!#$%&'*+.^_`|~0-9a-z-]+$/.test(name)) throw TypeError("Invalid HTTP header name");
        const entries = Array.isArray(value) ? value.map(String) : [String(value)];
        values.set(name, [...(values.get(name) ?? []), ...entries]);
      },
      TryAddWithoutValidation(name, value) {
        try { this.Add(name, value); return true; }
        catch { return false; }
      },
      GetValues(name) {
        if (!values.has(key(name))) throw Error("HTTP header was not found");
        return values.get(key(name)).slice();
      },
      Contains(name) { return values.has(key(name)); },
      Remove(name) { return values.delete(key(name)); },
      Clear() { values.clear(); },
      get ContentType() {
        if (!values.has("content-type")) return null;
        const raw = values.get("content-type")[0];
        const [type, ...parameters] = raw.split(";");
        const charset = parameters.map(value => value.trim()).find(value => /^charset=/i.test(value));
        return {MediaType: type.trim(), CharSet: charset?.slice(8).replace(/^"|"$/g, "") ?? null, toString: () => raw};
      },
      get ContentLength() {
        return values.has("content-length") ? Number(values.get("content-length")[0]) : null;
      }
    };
  }

  function decode(base64) {
    const bytes = [];
    let value = 0, bits = 0;
    for (const char of base64) {
      if (char === "=") break;
      value = (value << 6) | base64Digits.indexOf(char);
      bits += 6;
      if (bits >= 8) {
        bits -= 8;
        bytes.push((value >> bits) & 255);
      }
    }
    return bytes;
  }

  function content(value, mediaType) {
    const fields = new Map([["content-type", [mediaType]]]);
    return {
      Headers: headers(fields),
      ReadAsStringAsync: () => task(() => value)
    };
  }

  function jsonText(value) {
    if (typeof value === "string") return value;
    // System.Text.Json escapes these code units in strings using upper-case hex.
    return JSON.stringify(value).replace(/\\(?:u[\da-f]{4}|.)|[<>&+'`\u007f-\uffff]/gi, char => {
      if (char === '\\"') return "\\u0022";
      if (char.startsWith("\\u")) return "\\u" + char.slice(2).toUpperCase();
      if (char.startsWith("\\")) return char;
      return "\\u" + char.charCodeAt(0).toString(16).toUpperCase().padStart(4, "0");
    });
  }

  const StringContent = value => content(String(value), "text/plain; charset=utf-8");
  const JsonContent = value => content(jsonText(value), "application/json; charset=utf-8");
  function FormUrlEncodedContent(values) {
    const escape = value => encodeURIComponent(value ?? "").replace(/[!'()*]/g, char =>
      "%" + char.charCodeAt(0).toString(16).toUpperCase()).replace(/%20/g, "+");
    const pairs = Array.isArray(values) ? values : Object.entries(values);
    return content(pairs.map(pair => {
      const [key, value] = Array.isArray(pair) ? pair : [pair.Key, pair.Value];
      return escape(key) + "=" + escape(value);
    }).join("&"), "application/x-www-form-urlencoded");
  }

  function dispatch(method, url, body) {
    const requestHeaders = Object.fromEntries([...defaults].map(([key, values]) => [key, values.join(", ")]));
    if (body?.Headers?.ContentType) requestHeaders["content-type"] = body.Headers.ContentType.toString();
    const text = body == null ? null : body.ReadAsStringAsync().Result;
    return send("http", {method, url: String(url), headers: requestHeaders, body: text, binary: true});
  }

  function wrapResponse(wire) {
    const general = new Map(), content = new Map();
    for (const [key, value] of wire.headers) {
      const name = key.toLowerCase(), bucket = contentHeader(name) ? content : general;
      const list = bucket.get(name) ?? [];
      list.push(value);
      bucket.set(name, list);
    }
    const reply = {
      StatusCode: wire.status,
      ReasonPhrase: wire.reason,
      IsSuccessStatusCode: wire.status >= 200 && wire.status <= 299,
      Content: {
        Headers: headers(content),
        ReadAsStringAsync: () => task(() => wire.text),
        ReadAsByteArrayAsync: () => task(() => decode(wire.bytes))
      },
      Headers: headers(general),
      EnsureSuccessStatusCode() {
        if (!this.IsSuccessStatusCode) {
          throw Error("Response status code does not indicate success: " + this.StatusCode + " (" + this.ReasonPhrase + ").");
        }
        return this;
      }
    };
    return reply;
  }

  const response = (method, url, body) => task(() => wrapResponse(dispatch(method, url, body)));
  const read = (url, getter) => task(() => response("GET", url).Result.EnsureSuccessStatusCode().Content[getter]().Result);
  const http = {
    DefaultRequestHeaders: headers(defaults),
    GetAsync: url => response("GET", url),
    GetStringAsync: url => read(url, "ReadAsStringAsync"),
    GetByteArrayAsync: url => read(url, "ReadAsByteArrayAsync"),
    PostAsync: (url, body) => response("POST", url, body),
    PutAsync: (url, body) => response("PUT", url, body),
    PatchAsync: (url, body) => response("PATCH", url, body),
    DeleteAsync: url => response("DELETE", url)
  };
  return { http, StringContent, JsonContent, FormUrlEncodedContent };
}
