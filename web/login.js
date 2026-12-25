const $ = (id) => document.getElementById(id);

function showRegistration(active) {
  $("login-form").hidden = active;
  $("register-form").hidden = !active;
  $("auth-title").textContent = active ? "注册白名单账号" : "登录后继续使用";
  $("auth-switch").textContent = active ? "返回登录" : "注册账号";
  $("auth-switch").setAttribute("aria-expanded", String(active));
  $("login-error").hidden = true;
  $("register-error").hidden = true;
  $("register-success").hidden = true;
  $("login-form").reset();
  $("register-form").reset();
  $(active ? "register-username" : "username").focus();
}

async function submitCredentials(action, username, password, fallback) {
  const response = await fetch(`/api/${action}`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({username, password}),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || fallback);
}

async function checkStatus() {
  const response = await fetch("/api/auth/status");
  const status = await response.json();
  if (status.authenticated) window.location.replace("/");
  $("setup-note").hidden = status.configured;
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("login-button");
  const error = $("login-error");
  button.disabled = true;
  $("auth-switch").disabled = true;
  error.hidden = true;
  try {
    await submitCredentials("login", $("username").value, $("password").value, "登录失败，请稍后重试");
    window.location.replace("/");
  } catch (reason) {
    error.textContent = reason.message;
    error.hidden = false;
    button.disabled = false;
    $("auth-switch").disabled = false;
  }
});

$("auth-switch").addEventListener("click", () => showRegistration($("register-form").hidden));

$("register-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("register-button");
  const error = $("register-error");
  const username = $("register-username").value.trim();
  const password = $("register-password").value;
  error.hidden = true;
  if (password !== $("register-confirm").value) {
    error.textContent = "两次输入的密码不一致";
    error.hidden = false;
    $("register-confirm").focus();
    return;
  }
  button.disabled = true;
  $("auth-switch").disabled = true;
  try {
    await submitCredentials("register", username, password, "注册失败，请稍后重试");
    showRegistration(false);
    $("username").value = username;
    $("password").focus();
    $("register-success").textContent = "注册成功，请使用刚设置的密码登录。";
    $("register-success").hidden = false;
  } catch (reason) {
    error.textContent = reason.message;
    error.hidden = false;
  } finally {
    button.disabled = false;
    $("auth-switch").disabled = false;
  }
});

checkStatus().catch(() => {
  $("login-error").textContent = "服务暂时无法响应，请确认本地服务正在运行";
  $("login-error").hidden = false;
});
