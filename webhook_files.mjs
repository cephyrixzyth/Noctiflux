// This function runs in the script guest. Filesystem operations stay in the host.
export function createWebhookFiles(send, helpers, streams, windows = false) {
  class EnumerationOptions {
    #depth = 2147483647;
    RecurseSubdirectories = false;
    IgnoreInaccessible = true;
    AttributesToSkip = 6;
    MatchType = 0;
    MatchCasing = 0;
    ReturnSpecialDirectories = false;
    BufferSize = 0;

    get MaxRecursionDepth() { return this.#depth; }
    set MaxRecursionDepth(value) {
      if (!Number.isInteger(value) || value < 0 || value > 2147483647) {
        throw RangeError("MaxRecursionDepth must be a non-negative 32-bit integer");
      }
      this.#depth = value;
    }
    ToString() { return "System.IO.EnumerationOptions"; }
    toString() { return this.ToString(); }
  }

  class FileStreamOptions {
    constructor() {
      const between = (value, min, max) => Number.isSafeInteger(value) && value >= min && value <= max;
      const fields = {
        Mode: [3, value => between(value, 1, 6)],
        Access: [1, value => between(value, 1, 3)],
        Share: [1, value => between(value, 0, 23) && (value & ~23) === 0],
        BufferSize: [4096, value => between(value, 0, 2147483647)],
        Options: [0, value => between(value, -2147483648, 2147483647) && (value & ~0xdc004000) === 0],
        PreallocationSize: [0, value => between(value, 0, Number.MAX_SAFE_INTEGER)],
        UnixCreateMode: [null, value => value === null || between(value, 0, 0o7777)]
      };
      for (const [name, [initial, valid]] of Object.entries(fields)) {
        let value = initial;
        Object.defineProperty(this, name, {enumerable: true, get: () => value,
          set: next => {
            if (!valid(next)) throw RangeError("Invalid FileStreamOptions." + name);
            if (windows && name === "UnixCreateMode" && next !== null) {
              throw Error("Unix file modes are not supported on this platform.");
            }
            value = next;
          }});
      }
    }

    ToString() { return "System.IO.FileStreamOptions"; }
    toString() { return this.ToString(); }
  }

  function enumType(values) {
    return Object.freeze(Object.assign(function () { throw TypeError("Expected an enum value"); }, values));
  }
  function DirectoryInfo(path) { return read(path, true); }
  function FileInfo(path) { return read(path, false); }

  function read(path, directory) {
    if (path == null) throw TypeError("Expected a filename");
    const filename = String(path);
    const operation = directory ? "directoryInfo" : "fileInfo";
    return fileSystemInfo(send(operation, {filename}), directory, filename);
  }

  function fileSystemInfo(snapshot, directory, original = snapshot.FullName) {
    const info = Object.create((directory ? DirectoryInfo : FileInfo).prototype);
    const operation = directory ? "directoryInfo" : "fileInfo";
    let current = snapshot;
    let observed = false;
    const canMutate = helpers.includes("filesystemMutation");
    const dateFields = ["CreationTime", "LastWriteTime", "LastAccessTime"];

    function change(operation, options = {}) {
      return send("filesystemMutation", {operation, directory, filename: current.LookupPath ?? current.FullName, ...options});
    }

    function replaceMetadata(refreshed) {
      if (current.LookupPath) {
        const {LookupPath, Name, FullName, Extension, DirectoryName} = current;
        Object.assign(refreshed, {LookupPath, Name, FullName, Extension, DirectoryName});
        if (refreshed.Exists) refreshed.Attributes |= 2;
      }
      if (directory && current.FullName.endsWith("/") && !refreshed.FullName.endsWith("/")) refreshed.FullName += "/";
      current = refreshed;
      update();
    }

    function setting(name, read, write) {
      Object.defineProperty(info, name, {configurable: true, enumerable: true, get: read, set: write});
    }

    function update() {
      for (const name of ["Length", "IsReadOnly", "Exists", "Attributes", "UnixFileMode", ...dateFields]) delete info[name];
      Object.assign(info, current);
      setting("Exists", () => { observed = true; return current.Exists; });
      delete info.LookupPath;
      for (const field of dateFields) {
        const read = () => new Date(current[field] ?? -11644473600000);
        const write = canMutate ? value => {
          if (!(value instanceof Date) || !Number.isFinite(value.getTime())) throw TypeError("Expected a valid date");
          replaceMetadata(change("metadata", {field, value: value.getTime()}));
        } : undefined;
        setting(field, read, write);
        setting(field + "Utc", read, write);
      }
      for (const field of ["Attributes", "UnixFileMode", ...(directory ? [] : ["IsReadOnly"])]) {
        const write = canMutate ? value => replaceMetadata(change("metadata", {field, value})) : undefined;
        setting(field, () => {
          if (field === "IsReadOnly" && current.Attributes === -1) throw Error("Could not find file: " + current.FullName);
          return current[field];
        }, write);
      }
      if (directory) {
        delete info.DirectoryName;
        delete info.IsReadOnly;
      } else {
        const missing = () => { throw Error("Could not find file: " + info.FullName); };
        if (!current.Exists) Object.defineProperty(info, "Length", {configurable: true, get: missing});
      }
    }

    function list(kind, pattern = "*", option = 0) {
      if (option instanceof EnumerationOptions) {
        const fields = ["RecurseSubdirectories", "IgnoreInaccessible", "AttributesToSkip", "MatchType",
                        "MatchCasing", "ReturnSpecialDirectories", "MaxRecursionDepth"];
        option = Object.fromEntries(fields.map(key => [key, option[key]]));
      }
      const filename = current.LookupPath ?? current.FullName;
      return send("directoryEntries", {filename, pattern, option, kind}).map(entry =>
        fileSystemInfo(entry, Boolean(entry.Attributes & 16)));
    }
    function get(kind, pattern, option) {
      const entries = list(kind, pattern, option);
      Object.defineProperty(entries, "Length", {get: () => entries.length});
      return entries;
    }
    function enumerate(kind, pattern, option) {
      return {[Symbol.iterator]: function* () { yield* list(kind, pattern, option); }};
    }
    function folder(path) {
      if (path === null) return null;
      return helpers.includes("directoryInfo") ? read(path, true) : {FullName: path, Name: path.split("/").pop() || "/"};
    }

    Object.defineProperties(info, {
      toString: {value: () => original},
      ToString: {value: () => original},
      Refresh: {value: () => {
        replaceMetadata(send(operation, {filename: current.LookupPath ?? current.FullName}));
        return null;
      }}
    });
    if (directory) {
      Object.defineProperties(info, {
        Parent: {get: () => folder(current.DirectoryName)},
        Root: {get: () => folder("/")},
        GetFiles: {value: (pattern, option) => get("file", pattern, option)},
        GetDirectories: {value: (pattern, option) => get("directory", pattern, option)},
        GetFileSystemInfos: {value: (pattern, option) => get("all", pattern, option)},
        EnumerateFiles: {value: (pattern, option) => enumerate("file", pattern, option)},
        EnumerateDirectories: {value: (pattern, option) => enumerate("directory", pattern, option)},
        EnumerateFileSystemInfos: {value: (pattern, option) => enumerate("all", pattern, option)}
      });
    } else {
      Object.defineProperty(info, "Directory", {enumerable: true, get: () => folder(current.DirectoryName)});
      if (streams) {
        const open = (mode, access, share, kind, settings) => streams.open(current.FullName, mode, access, share, kind, settings);
        Object.defineProperties(info, {
          OpenRead: {value: () => open(3, 1, 1)},
          OpenWrite: {value: () => open(4, 2, 0)},
          Create: {value: () => open(2, 3, 0)},
          Open: {value: (mode, access = mode === 6 ? 2 : 3, share = 0) => {
            if (!(mode instanceof FileStreamOptions)) return open(mode, access, share);
            return open(mode.Mode, mode.Access, mode.Share, "binary", {
              options: mode.Options, allocation: mode.PreallocationSize,
              bufferSize: mode.BufferSize, permissions: mode.UnixCreateMode
            });
          }},
          OpenText: {value: () => open(3, 1, 1, "reader")},
          CreateText: {value: () => open(2, 2, 1, "writer")},
          AppendText: {value: () => open(6, 2, 1, "writer")}
        });
      }
    }
    if (canMutate) {
      Object.defineProperties(info, {
        MoveTo: {value: (destination, overwrite = false) => {
          if (destination == null) throw TypeError("Expected a destination path");
          current = change("move", {destination: String(destination), overwrite});
          original = String(destination);
          update();
          return null;
        }},
        Delete: {value: (recursive = false) => {
          current = change("delete", {recursive});
          update();
          return null;
        }}
      });
      if (directory) {
        Object.defineProperties(info, {
          Create: {value: () => {
            current = change("create");
            update();
            return null;
          }},
          CreateSubdirectory: {value: destination => {
            if (destination == null) throw TypeError("Expected a subdirectory path");
            const created = change("create-subdirectory", {destination: String(destination)});
            if (!observed && !current.Exists) {
              current = send(operation, {filename: current.LookupPath ?? current.FullName});
              update();
            }
            return fileSystemInfo(created, true);
          }}
        });
      } else {
        Object.defineProperty(info, "CopyTo", {value: (destination, overwrite = false) => {
          if (destination == null) throw TypeError("Expected a destination path");
          return fileSystemInfo(change("copy", {destination: String(destination), overwrite}), false);
        }});
      }
    }
    update();
    return info;
  }

  const globals = {};
  if (helpers.includes("fileInfo")) globals.FileInfo = path => read(path, false);
  if (helpers.includes("directoryInfo")) {
    globals.DirectoryInfo = path => read(path, true);
    const IO = {EnumerationOptions, DirectoryInfo, FileInfo,
      SearchOption: enumType({TopDirectoryOnly: 0, AllDirectories: 1}),
      MatchType: enumType({Simple: 0, Win32: 1}),
      MatchCasing: enumType({PlatformDefault: 0, CaseSensitive: 1, CaseInsensitive: 2}),
      UnixFileMode: enumType({None: 0, OtherExecute: 1, OtherWrite: 2, OtherRead: 4,
        GroupExecute: 8, GroupWrite: 16, GroupRead: 32, UserExecute: 64, UserWrite: 128, UserRead: 256,
        StickyBit: 512, SetGroup: 1024, SetUser: 2048}),
      FileAttributes: enumType({None: 0, ReadOnly: 1, Hidden: 2, System: 4, Directory: 16, Archive: 32,
        Device: 64, Normal: 128, Temporary: 256, SparseFile: 512, ReparsePoint: 1024, Compressed: 2048,
        Offline: 4096, NotContentIndexed: 8192, Encrypted: 16384, IntegrityStream: 32768, NoScrubData: 131072})
    };
    if (streams) Object.assign(IO, {
      FileStreamOptions,
      FileMode: enumType({CreateNew: 1, Create: 2, Open: 3, OpenOrCreate: 4, Truncate: 5, Append: 6}),
      FileAccess: enumType({Read: 1, Write: 2, ReadWrite: 3}),
      FileShare: enumType({None: 0, Read: 1, Write: 2, ReadWrite: 3, Delete: 4, Inheritable: 16}),
      FileOptions: enumType({None: 0, Encrypted: 16384, DeleteOnClose: 67108864, SequentialScan: 134217728,
        RandomAccess: 268435456, Asynchronous: 1073741824, WriteThrough: -2147483648}),
      SeekOrigin: enumType({Begin: 0, Current: 1, End: 2})
    });
    const System = {IO: Object.freeze(IO)};
    if (streams) Object.assign(System, {
      Text: Object.freeze({Encoding: Object.freeze({UTF8: streams.UTF8})}),
      Threading: streams.Threading,
      TimeSpan: streams.TimeSpan
    });
    globals.System = Object.freeze(System);
  }
  return globals;
}
