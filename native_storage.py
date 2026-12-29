"""Send a workflow file to one of the server's storage connections."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path

import native_files
import plugin_settings
import storage_clients
from native_variables import expand

UPLOAD = "storage.upload"
TYPES = {UPLOAD: ("Upload to Storage", 1, 2, 2, "fas fa-cloud-upload-alt")}
PREFIX = "storage:"


def supports(kind, model):
    texts = ("connection", "destination_path", "file")
    return (kind == UPLOAD and set(model) <= {*texts, "replace_existing"}
            and all(model.get(name) is None or isinstance(model[name], str) for name in texts)
            and type(model.get("replace_existing", False)) is bool)


def for_nodes(con, nodes):
    """The connections these elements use, as they are handed to the job."""
    import storage

    return {PREFIX + name: storage.connection(con, name) for name in {
        (node.get("model") or {}).get("connection") or "" for node in nodes if node.get("native") == UPLOAD}
        if name and con.execute(f"SELECT 1 FROM {storage.TABLE} WHERE name=?", (name,)).fetchone()}


@contextmanager
def opened(selected, working):
    if not selected or selected == str(working):
        with working.open("rb") as reader:
            yield reader
        return
    if Path(selected).is_absolute():
        root, local = native_files.mapping(selected)
    else:
        root, local = working.parent, native_files.relative_parts(selected)
    with ExitStack() as stack:
        folder = stack.enter_context(native_files.directory_fd(root))
        parent = native_files.descend(folder, local[:-1], stack)[-1]
        yield stack.enter_context(native_files.checked_file(parent, local[-1]))


def upload(model, working, name, variables, log=None):
    chosen = model.get("connection") or ""
    config = plugin_settings.current(PREFIX + chosen)
    if not config:
        raise ValueError(f"There is no storage connection called '{chosen}'. Add it on the Storage page" if chosen
                         else "No storage connection is chosen")
    working = Path(working)
    selected = expand(model.get("file") or "", variables)
    if selected and selected != str(working):
        name = selected.replace("\\", "/").rpartition("/")[2]
    destination = expand(model.get("destination_path") or "", variables).replace("\\", "/")
    # A path that ends in a slash, or none at all, is a folder that gets the file under its own name.
    path = storage_clients.join(destination, name if not destination.strip() or destination.endswith("/") else "")
    with opened(selected, working) as reader, storage_clients.connect(config) as client:
        size = os.fstat(reader.fileno()).st_size
        if not model.get("replace_existing") and client.size(path) is not None:
            if log:
                log(f"Info: {path} is already on {chosen}")
            return 2
        client.send(path, reader, size)
        stored = client.size(path)
        if stored != size:
            raise ValueError(f"{chosen} reports {stored} of {size} bytes for {path}")
    if log:
        log(f"Info: Uploaded {path} to {chosen}")
    return 1
