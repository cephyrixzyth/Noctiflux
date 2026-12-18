// This code runs in QuickJS. The host owns the file descriptors.
export function createWebhookStreams(send, task, cancellation) {
  const digits = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  const limit = 1024 * 1024;
  const binaryStreams = new WeakSet();
  const runAsync = (token, action) => task(() => {
    cancellation.check(token);
    return action();
  });

  function encode(bytes) {
    let output = "";
    for (let i = 0; i < bytes.length; i += 3) {
      const a = bytes[i], b = bytes[i+1] ?? 0, c = bytes[i+2] ?? 0;
      output += digits[a >> 2] + digits[((a & 3) << 4) | (b >> 4)] +
        (i+1 < bytes.length ? digits[((b & 15) << 2) | (c >> 6)] : "=") +
        (i+2 < bytes.length ? digits[c & 63] : "=");
    }
    return output;
  }

  function decode(encoded) {
    const bytes = [];
    for (let i = 0; i < encoded.length; i += 4) {
      const a = digits.indexOf(encoded[i]), b = digits.indexOf(encoded[i+1]);
      const c = digits.indexOf(encoded[i+2]), d = digits.indexOf(encoded[i+3]);
      bytes.push((a << 2) | (b >> 4));
      if (c !== -1) bytes.push(((b & 15) << 4) | (c >> 2));
      if (d !== -1) bytes.push(((c & 3) << 6) | d);
    }
    return bytes;
  }

  function lengthOf(value, offset, count) {
    if (!value || !Number.isSafeInteger(value.length) || !Number.isSafeInteger(offset) ||
        !Number.isSafeInteger(count) || offset < 0 || count < 0 || count > limit || offset+count > value.length) {
      throw RangeError("Invalid stream buffer range");
    }
  }

  function encodeRange(buffer, offset, count) {
    lengthOf(buffer, offset, count);
    const bytes = Array.from({length: count}, (_, i) => buffer[offset+i]);
    if (bytes.some(byte => !Number.isInteger(byte) || byte < 0 || byte > 255)) {
      throw RangeError("Expected byte values between 0 and 255");
    }
    return encode(bytes);
  }

  const UTF8 = Object.freeze({
    WebName: "utf-8",
    CodePage: 65001,
    GetBytes(text) {
      const encoded = send("filesystemStream", {action: "encode-utf8", value: text});
      const bytes = new Uint8Array(decode(encoded));
      Object.defineProperty(bytes, "Length", {get: () => bytes.length});
      return bytes;
    },
    GetString(bytes, offset = 0, count = bytes?.length - offset) {
      return send("filesystemStream", {action: "decode-utf8", value: encodeRange(bytes, offset, count)});
    }
  });

  function open(filename, mode, access, share, kind = "binary", settings = {}) {
    const handle = send("filesystemStream", {action: "open", filename, mode, access, share, kind, ...settings});
    let closed = false;
    function call(action, fields = {}) {
      if (closed) throw Error("File stream is closed");
      return send("filesystemStream", {action, id: handle.id, ...fields});
    }
    function close() {
      if (!closed) {
        closed = true;
        return send("filesystemStream", {action: "close", id: handle.id});
      }
      return null;
    }
    const lifetime = {Close: close, Dispose: close};
    if (kind === "reader") {
      return {
        ...lifetime,
        get EndOfStream() { return call("at-end"); },
        Peek: () => call("peek"),
        Read: () => call("read-character"),
        ReadLine: () => call("read-line"),
        ReadLineAsync: token => runAsync(token, () => call("read-line")),
        ReadToEnd: () => call("read-to-end"),
        ReadToEndAsync: token => runAsync(token, () => call("read-to-end"))
      };
    }
    if (kind === "writer") {
      const defaultNewLine = handle.newLine ?? "\n";
      let newLine = defaultNewLine, autoFlush = false;
      function write(value, line) {
        let text = value == null ? "" : typeof value === "boolean" ? (value ? "True" : "False") : String(value);
        if (line) text += newLine;
        call("text-write", {value: text});
        if (autoFlush) call("flush");
        return null;
      }
      return {
        ...lifetime,
        DisposeAsync: () => task(close),
        Write: value => write(value, false),
        WriteAsync: value => task(() => write(value, false)),
        WriteLine: value => write(value, true),
        WriteLineAsync: value => task(() => write(value, true)),
        Flush: () => call("flush"),
        FlushAsync: token => runAsync(token, () => call("flush")),
        get AutoFlush() { return autoFlush; },
        set AutoFlush(value) {
          if (value) call("flush");
          autoFlush = Boolean(value);
        },
        get NewLine() { return newLine; },
        set NewLine(value) { newLine = value == null ? defaultNewLine : String(value); }
      };
    }
    function copyTo(destination, bufferSize = 81920, token) {
      if (!binaryStreams.has(destination) || destination === stream || !destination.CanWrite || !stream.CanRead) {
        throw TypeError("Expected separate readable and writable file streams");
      }
      if (!Number.isSafeInteger(bufferSize) || bufferSize <= 0) throw RangeError("Invalid copy buffer size");
      const buffer = new Uint8Array(Math.min(bufferSize, limit));
      for (;;) {
        cancellation.check(token);
        const count = stream.Read(buffer, 0, buffer.length);
        if (!count) break;
        cancellation.check(token);
        destination.Write(buffer, 0, count);
      }
      return null;
    }
    const stream = {
      ...lifetime,
      DisposeAsync: () => task(close),
      Name: handle.name,
      IsAsync: handle.async,
      get CanRead() { return !closed && handle.read; },
      get CanWrite() { return !closed && handle.write; },
      get CanSeek() { return !closed; },
      get Length() { return call("length"); },
      get Position() { return call("position"); },
      set Position(offset) { call("seek", {offset, origin: 0}); },
      Seek: (offset, origin) => call("seek", {offset, origin}),
      SetLength: length => call("truncate", {length}),
      Flush: (disk = false) => call("flush", {disk}),
      FlushAsync: token => runAsync(token, () => call("flush")),
      ReadByte: () => decode(call("read", {count: 1}))[0] ?? -1,
      Read(buffer, offset, count) {
        lengthOf(buffer, offset, count);
        const bytes = decode(call("read", {count}));
        for (let i = 0; i < bytes.length; i++) buffer[offset+i] = bytes[i];
        return bytes.length;
      },
      ReadAsync(buffer, offset, count, token) {
        lengthOf(buffer, offset, count);
        return runAsync(token, () => stream.Read(buffer, offset, count));
      },
      WriteByte: byte => call("write-byte", {value: encodeRange([byte], 0, 1)}),
      Write(buffer, offset, count) {
        return call("write", {value: encodeRange(buffer, offset, count)});
      },
      WriteAsync(buffer, offset, count, token) {
        lengthOf(buffer, offset, count);
        return runAsync(token, () => stream.Write(buffer, offset, count));
      },
      CopyTo: (destination, bufferSize) => copyTo(destination, bufferSize),
      CopyToAsync(destination, bufferSize, token) {
        if (cancellation.isToken(bufferSize)) {
          token = bufferSize;
          bufferSize = undefined;
        }
        return runAsync(token, () => copyTo(destination, bufferSize, token));
      }
    };
    binaryStreams.add(stream);
    return stream;
  }
  return {open, UTF8, Threading: cancellation.namespace, TimeSpan: cancellation.TimeSpan};
}
