function saveFlowDownload(blob, name) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

window.exportDefinition = async (flow, endpoint="/definition-export/") => {
  const response = await fetch(endpoint + flow.id + (endpoint === '/failure-export/' ? '/file' : ''));
  if (!response.ok) throw Error((await response.json()).error || 'Export failed');
  const blob = new Blob([JSON.stringify(await response.json(), null, 2)], {type:'application/json'});
  saveFlowDownload(blob, flow.name + '.blueprint.json');
};

window.exportSelectedDefinitions = async ids => {
  const response = await fetch('/definition-export/selection', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ids})
  });
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    throw Error(detail.error || 'Export failed');
  }
  const encoded = response.headers.get('Content-Disposition')?.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  if (!encoded) throw Error('The export did not include a filename');
  saveFlowDownload(await response.blob(), decodeURIComponent(encoded));
};
