(() => {
  const conditions = ["Extension is", "Filename contains", "Size at least (bytes)", "Variable equals", "Original name ends with"];
  const dialog = document.createElement("dialog");
  dialog.className = "graph-dialog";
  dialog.innerHTML = `<form><h2>Branching blueprint</h2>
    <label>Blueprint name<input name="title" required maxlength="200"></label>
    <label>Start at<select name="start"></select></label>
    <div class="graph-workspace"><div><div class="graph-viewport" aria-label="Blueprint canvas">
      <div class="graph-surface"><svg aria-hidden="true"><defs><marker id="hf-arrow" viewBox="0 0 10 10" markerWidth="6" markerHeight="6" refX="9" refY="5" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" style="fill:var(--warn)"/></marker></defs><g class="graph-paths"></g></svg><div class="graph-layer"></div></div>
      </div><p class="connection-hint" aria-live="polite" hidden></p><button type="button" class="add">Add node</button></div>
      <div class="nodes"></div></div>
    <footer><button type="button" class="cancel">Cancel</button><button class="hot">Save blueprint</button></footer>
    <p role="alert"></p></form>`;
  const style = document.createElement("style");
  style.textContent = `.graph-dialog{width:min(1180px,96vw);max-height:94vh;overflow:auto}
    .graph-workspace{display:grid;grid-template-columns:minmax(0,1fr) minmax(190px,260px);gap:14px}
    .graph-viewport{max-height:52vh;min-height:220px;overflow:auto;border:1px solid var(--line2);border-radius:8px;background-color:var(--bg);background-image:radial-gradient(var(--line) 1px,transparent 1px);background-size:16px 16px}
    .graph-surface{position:relative}.graph-surface svg,.graph-layer{position:absolute;inset:0;width:100%;height:100%}
    .graph-paths .edge{fill:none;stroke:var(--muted);stroke-width:2.3}.graph-paths .yes{stroke:var(--good)}.graph-paths .no{stroke:var(--warn)}
    .graph-card{position:absolute;width:170px;height:68px;border:1px solid var(--line2);background:var(--chip);border-radius:8px}
    .graph-card.selected{outline:2px solid var(--accent);outline-offset:1px}
    .graph-handle{position:absolute;inset:0;border:0;background:none;text-align:left;touch-action:none;cursor:grab;padding:7px 44px 7px 9px;overflow:hidden}.graph-handle:active{cursor:grabbing}
    .graph-handle small{overflow:hidden;white-space:nowrap;text-overflow:ellipsis;margin:0;font-size:10px}
    .graph-handle strong{display:block;font-size:12px;line-height:1.2}
    .graph-port{position:absolute;right:-2px;padding:1px 4px;font-size:10px;min-width:30px;background:var(--panel);border-radius:3px}
    .graph-port.next{top:32px}.graph-port.yes{top:21px;color:var(--good)}.graph-port.no{top:43px;color:var(--bad)}.graph-port[aria-pressed=true]{outline:2px solid var(--link)}
    .graph-dialog .nodes fieldset{min-width:0;overflow-wrap:anywhere}.graph-dialog .add{margin-top:8px}
    @media(max-width:740px){.graph-workspace{grid-template-columns:minmax(0,1fr)}.graph-viewport{max-height:40vh}}`;
  document.head.append(style);
  document.body.append(dialog);
  const form = dialog.querySelector("form");
  const nodeList = dialog.querySelector(".nodes");
  const error = dialog.querySelector("[role=alert]");
  let ops = [], flows = [], nodes = [], start = "", serial = 0, editingId = null, editingVersion = null;

  const NS = "http://www.w3.org/2000/svg";
  const width = 170, height = 68, margin = 26;
  const surface = dialog.querySelector(".graph-surface");
  const layer = dialog.querySelector(".graph-layer");
  const paths = dialog.querySelector(".graph-paths");
  let selected = "", pending = null;
  const nodeTitle = n => n.op || n.condition || ("set" in n ? "Set variable" : "fail" in n ? "Fail blueprint" : "Run module");
  const linksFor = n => n.condition ? ["yes","no"] : "fail" in n ? [] : ["next"];
  const ports = {next:"Next", yes:"True", no:"False"};
  const clamp = (value, max) => Math.min(max, Math.max(0, value));
  function layout() {
    nodes.forEach((n, i) => {
      if (!Number.isFinite(n.x)) n.x = margin + (i % 3) * 234;
      if (!Number.isFinite(n.y)) n.y = margin + Math.floor(i / 3) * 126;
      n.x = clamp(n.x, 12000);
      n.y = clamp(n.y, 12000);
    });
    surface.style.width = Math.max(740, ...nodes.map(n => n.x + width + 100)) + "px";
    surface.style.height = Math.max(370, ...nodes.map(n => n.y + height + 100)) + "px";
  }
  function drawEdges() {
    paths.replaceChildren();
    const byId = new Map(nodes.map(n => [n.id,n]));
    for (const n of nodes) for (const link of linksFor(n)) {
      const target = byId.get(n[link]);
      if (!target) continue;
      const x = n.x + width, y = n.y + (link === "yes" ? 31 : link === "no" ? 53 : 42);
      const tx = target.x, ty = target.y + height / 2;
      const bend = Math.max(34, Math.abs(tx - x) / 2);
      const edge = document.createElementNS(NS,"path");
      edge.setAttribute("d", `M ${x} ${y} C ${x+bend} ${y}, ${tx-bend} ${ty}, ${tx} ${ty}`);
      edge.setAttribute("class", "edge " + link);
      edge.setAttribute("marker-end","url(#hf-arrow)");
      paths.append(edge);
    }
  }
  function choose(id) {
    if (pending && pending.id !== id) {
      const from = nodes.find(n => n.id === pending.id);
      if (from) from[pending.link] = id;
      pending = null;
    }
    selected = id;
    render();
  }
  function canvas() {
    layout();
    drawEdges();
    layer.replaceChildren();
    for (const n of nodes) {
      const card = document.createElement("div");
      card.className = "graph-card" + (n.id === selected ? " selected" : "");
      card.style.left = n.x + "px";
      card.style.top = n.y + "px";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "graph-handle";
      button.setAttribute("aria-label", "Edit node " + n.id + ": " + nodeTitle(n));
      const caption = document.createElement("small");
      caption.textContent = (n.id === start ? "Start · " : "") + "Node " + n.id;
      const title = document.createElement("strong");
      title.textContent = nodeTitle(n);
      button.append(caption,title);
      let drag = null, dragged = false;
      button.onpointerdown = e => {
        if (e.button !== 0) return;
        drag = {id:e.pointerId, x:e.clientX, y:e.clientY, left:n.x, top:n.y};
        dragged = false;
        button.setPointerCapture(e.pointerId);
      };
      button.onpointermove = e => {
        if (!drag || e.pointerId !== drag.id) return;
        const dx=e.clientX-drag.x, dy=e.clientY-drag.y;
        if (!dragged && Math.hypot(dx,dy) < 4) return;
        dragged = true;
        n.x = clamp(Math.round(drag.left+dx), 12000);
        n.y = clamp(Math.round(drag.top+dy), 12000);
        card.style.left = n.x + "px";
        card.style.top = n.y + "px";
        drawEdges();
      };
      button.onpointerup = () => { drag = null; layout(); };
      button.onpointercancel = () => { drag = null; };
      button.onclick = () => { if (!dragged) choose(n.id); dragged = false; };
      card.append(button);
      for (const link of linksFor(n)) {
        const port = document.createElement("button");
        port.type="button"; port.className="graph-port "+link;
        port.textContent=ports[link];
        port.title="Connect "+ports[link]+" output";
        port.setAttribute("aria-pressed",String(pending?.id === n.id && pending.link === link));
        port.onclick=() => {
          pending = pending?.id === n.id && pending.link === link ? null : {id:n.id,link};
          selected=n.id;
          render();
        };
        card.append(port);
      }
      layer.append(card);
    }
    const hint=dialog.querySelector(".connection-hint");
    hint.hidden=!pending;
    hint.textContent=pending ? "Choose the destination node for the "+ports[pending.link]+" output." : "";
  }

  function options(select, items, selected) {
    select.replaceChildren(...items.map(([value, label]) => new Option(label, value)));
    select.value = selected;
  }
  function field(parent, title, input) {
    const label = document.createElement("label");
    label.textContent = title;
    label.append(input);
    parent.append(label);
  }
  function render() {
    canvas();
    const targets = nodes.map(n => [n.id, "Node " + n.id]);
    options(form.elements.start, targets, start);
    nodeList.replaceChildren();
    for (const node of nodes.filter(n => n.id === selected)) {
      const box = document.createElement("fieldset");
      box.style.marginBottom = "1em";
      const legend = document.createElement("legend");
      legend.textContent = "Node " + node.id;
      box.append(legend);
      const type = document.createElement("select");
      const actions = [...ops, ...conditions, "Set variable", "Run module", "Fail blueprint"];
      options(type, actions.map(x => [x,x]), node.op || node.condition || ("set" in node ? "Set variable" : "fail" in node ? "Fail blueprint" : "Run module"));
      type.onchange = () => {
        const old = node.next ?? node.yes ?? null;
        const id = node.id;
        const index = nodes.indexOf(node);
        if (type.value === "Fail blueprint") {
          nodes[index] = {id, fail:"", next:null};
        } else if (type.value === "Set variable") {
          nodes[index] = {id, set:"", value:"", next:old};
        } else if (type.value === "Run module") {
          nodes[index] = {id, subflow:flows.find(f => f.id !== editingId)?.id ?? null, next:old};
        } else if (conditions.includes(type.value)) {
          nodes[index] = {id, condition:type.value, value:"", yes:old, no:null};
          if (type.value === "Variable equals") nodes[index].variable = "";
        } else {
          nodes[index] = {id, op:type.value, next:old};
        }
        Object.assign(nodes[index], {x:node.x, y:node.y});
        pending = null;
        render();
      };
      field(box, "Action or condition", type);
      if ("fail" in node) {
        const input = document.createElement("input");
        input.value = node.fail;
        input.maxLength = 1024;
        input.oninput = () => node.fail = input.value;
        field(box, "Failure reason", input);
      }
      if ("subflow" in node) {
        const select = document.createElement("select");
        options(select, flows.filter(f => f.id !== editingId).map(f => [f.id, f.name]), node.subflow);
        select.required = true;
        select.onchange = () => node.subflow = Number(select.value);
        field(box, "Saved blueprint", select);
      }
      if ("set" in node || node.condition === "Variable equals") {
        const prop = "set" in node ? "set" : "variable";
        const input = document.createElement("input");
        input.required = true;
        input.pattern = "[A-Za-z_][A-Za-z0-9_]{0,63}";
        input.value = node[prop];
        input.oninput = () => node[prop] = input.value;
        field(box, "Variable name", input);
      }
      if (node.condition || "set" in node) {
        const input = document.createElement("input");
        const numeric = node.condition === conditions[2];
        input.type = numeric ? "number" : "text";
        input.required = node.condition !== "Variable equals" && !("set" in node);
        if (numeric) input.min = "0";
        input.value = node.value;
        input.oninput = () => node.value = numeric ? Number(input.value) : input.value;
        field(box, "set" in node ? "Value" : "Compare with", input);
      }
      for (const link of node.condition ? ["yes","no"] : "fail" in node ? [] : ["next"]) {
        const select = document.createElement("select");
        options(select, [["","Finish"], ...targets.filter(([id]) => id !== node.id)], node[link] || "");
        select.onchange = () => { node[link] = select.value || null; pending = null; canvas(); };
        field(box, {next:"Continue to",yes:"When true",no:"When false"}[link], select);
      }
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove node";
      remove.disabled = nodes.length === 1;
      remove.onclick = () => {
        nodes = nodes.filter(n => n !== node);
        for (const other of nodes) {
          for (const link of ["next","yes","no"]) if (other[link] === node.id) other[link] = null;
        }
        if (start === node.id) start = nodes[0].id;
        selected = start;
        pending = null;
        render();
      };
      box.append(remove);
      nodeList.append(box);
    }
  }
  function add() {
    let id;
    do { id = String(++serial); } while (nodes.some(n => n.id === id));
    const prev = nodes.at(-1);
    if (prev && !("fail" in prev) && prev.next === null) prev.next = id;
    nodes.push({id, op:ops[0], next:null});
    if (!start) start = id;
    selected = id;
    pending = null;
    render();
  }
  form.elements.start.onchange = e => { start = e.target.value; canvas(); };
  dialog.querySelector(".add").onclick = add;
  dialog.querySelector(".cancel").onclick = () => dialog.close();
  form.onsubmit = async e => {
    e.preventDefault();
    e.submitter.disabled = true;
    try {
      const res = await fetch("/flows", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({...(editingId ? {id:editingId, version:editingVersion} : {}), name:form.elements.title.value, steps:{start,nodes}})
      });
      if (!res.ok) throw await refusal(res, "Could not save the blueprint");
      dialog.close();
      refresh().catch(() => {});
    } catch (err) { error.textContent = err.message; }
    finally { e.submitter.disabled = false; }
  };
  window.editGraph = flow => {
    editingId = flow.id;
    editingVersion = flow.version;
    nodes = structuredClone(flow.steps.nodes);
    start = flow.steps.start;
    selected = start;
    pending = null;
    serial = 0;
    form.reset();
    form.elements.title.value = flow.name;
    error.textContent = "";
    render();
    dialog.showModal();
  };
  window.renderGraph = data => {
    flows = data.flows;
    ops = data.ops;
    document.getElementById("graphCreate").onclick = () => {
      editingId = null;
      nodes = [];
      start = "";
      serial = 0;
      form.reset();
      error.textContent = "";
      add();
      dialog.showModal();
    };
  };
})();
