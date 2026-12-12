const get = id => document.getElementById(id);
const invoke = request => window.__TAURI_INTERNALS__.invoke("desktop_sync", {request});
const feedback = get("feedback");
const buttons = [...document.querySelectorAll("button")];
let projectId = "";
invoke({action:"current", cloudUrl:""}).then(id => {
  projectId = id;
  get("project").textContent = id || "请先在建模窗口打开一个项目";
}).catch(error => { feedback.textContent = String(error); });
for (const button of buttons) button.addEventListener("click", async () => {
  if (!get("origin").reportValidity()) return;
  const action = button.dataset.action;
  const request = {action, cloudUrl: get("origin").value.trim(), projectId,
    cloudProjectId: get("target").value.trim()};
  if (action === "login") {
    request.email = get("email").value;
    request.password = get("password").value;
    request.code = get("code").value;
    get("password").value = "";
    get("code").value = "";
  }
  buttons.forEach(b => { b.disabled = true; });
  feedback.textContent = "正在处理…";
  try {
    feedback.textContent = await invoke(request);
    if (action === "login") document.querySelector("details").open = false;
  } catch (error) { feedback.textContent = String(error); }
  finally { buttons.forEach(b => { b.disabled = false; }); }
});
