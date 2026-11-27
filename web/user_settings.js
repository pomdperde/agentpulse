// ---------- 模型配置（用户级） ----------
const modelDrawer = $("#model-drawer");
const modelMask = $("#model-mask");
let modelClearChat = false;
let modelClearNcbi = false;

function modelToast(text, kind) {
  const el = $("#model-toast");
  el.textContent = text || "";
  el.className = "hint" + (kind ? " " + kind : "");
}

function toggleSecret(input, button) {
  const hidden = input.type === "password";
  input.type = hidden ? "text" : "password";
  button.textContent = hidden ? "隐藏" : "显示";
}

function renderModelStatus(data) {
  const chat = data.chat || {};
  const ncbi = data.ncbi || {};
  const ready = !!chat.configured;
  const status = $("#model-status");
  status.textContent = ready
    ? `已配置模型 Key ${chat.key_hint}，任务可使用模型分析`
    : "未配置模型 Key，任务将走规则模式";
  status.classList.toggle("ok", ready);

  const chatHint = $("#model-key-hint");
  chatHint.textContent = ready ? chat.key_hint || "已配置" : "未配置";
  const ncbiHint = $("#model-ncbi-hint");
  ncbiHint.textContent = ncbi.configured ? ncbi.key_hint || "已配置" : "未配置";

  if (chat.default_base_url) $("#model-base").placeholder = chat.default_base_url;
  if (chat.default_model) $("#model-name").placeholder = chat.default_model;
}

async function loadModelSettings() {
  const res = await apiFetch("/api/user/settings");
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || "HTTP " + res.status);
  renderModelStatus(data);
  $("#model-base").value = (data.chat && data.chat.base_url) || "";
  $("#model-name").value = (data.chat && data.chat.model) || "";
  $("#model-email").value = data.contact_email || "";
  $("#model-key").value = "";
  $("#model-ncbi").value = "";
  $("#model-key").type = "password";
  $("#model-ncbi").type = "password";
  $("#model-key-eye").textContent = "显示";
  $("#model-ncbi-eye").textContent = "显示";
  modelClearChat = false;
  modelClearNcbi = false;
}

async function openModel() {
  modelToast("");
  modelDrawer.classList.remove("hidden");
  modelMask.classList.remove("hidden");
  try {
    await loadModelSettings();
  } catch (e) {
    modelToast(e.message, "er");
  }
}

function closeModel() {
  modelDrawer.classList.add("hidden");
  modelMask.classList.add("hidden");
}

async function saveModel(options = {}) {
  const payload = {
    chat_base_url: $("#model-base").value.trim(),
    chat_model: $("#model-name").value.trim(),
    contact_email: $("#model-email").value.trim(),
  };
  const typedChat = $("#model-key").value.trim();
  const typedNcbi = $("#model-ncbi").value.trim();
  if (typedChat) payload.chat_api_key = typedChat;
  if (typedNcbi) payload.ncbi_api_key = typedNcbi;
  if (modelClearChat) payload.chat_api_key = "";
  if (modelClearNcbi) payload.ncbi_api_key = "";

  const btn = $("#model-save");
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/user/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "HTTP " + res.status);
    renderModelStatus(data);
    $("#model-key").value = "";
    $("#model-ncbi").value = "";
    modelClearChat = false;
    modelClearNcbi = false;
    if (!options.silent) modelToast("配置已保存", "ok");
    return true;
  } catch (e) {
    modelToast(e.message, "er");
    return false;
  } finally {
    btn.disabled = false;
  }
}

$("#model-btn").addEventListener("click", openModel);
$("#model-close").addEventListener("click", closeModel);
modelMask.addEventListener("click", closeModel);
$("#model-key-eye").addEventListener("click", () => toggleSecret($("#model-key"), $("#model-key-eye")));
$("#model-ncbi-eye").addEventListener("click", () => toggleSecret($("#model-ncbi"), $("#model-ncbi-eye")));
$("#model-key").addEventListener("input", () => { modelClearChat = false; });
$("#model-ncbi").addEventListener("input", () => { modelClearNcbi = false; });

$("#model-save").addEventListener("click", () => saveModel());

$("#model-key-clear").addEventListener("click", async () => {
  $("#model-key").value = "";
  modelClearChat = true;
  if (await saveModel({ silent: true })) modelToast("模型 Key 已清除", "ok");
});

$("#model-ncbi-clear").addEventListener("click", async () => {
  $("#model-ncbi").value = "";
  modelClearNcbi = true;
  if (await saveModel({ silent: true })) modelToast("NCBI Key 已清除", "ok");
});

$("#model-test").addEventListener("click", async () => {
  if ($("#model-key").value.trim() || modelClearChat) {
    return modelToast("请先保存配置，再测试连接", "er");
  }
  const btn = $("#model-test");
  btn.disabled = true;
  modelToast("正在测试模型连接…");
  try {
    const res = await apiFetch("/api/user/settings/test-model", { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "HTTP " + res.status);
    modelToast(
      data.ok ? `连接成功：${data.model || "模型可用"}` : data.message || "连接失败",
      data.ok ? "ok" : "er"
    );
  } catch (e) {
    modelToast(e.message, "er");
  } finally {
    btn.disabled = false;
  }
});
