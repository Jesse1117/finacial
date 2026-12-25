const $ = (id) => document.getElementById(id);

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
  error.hidden = true;
  try {
    const response = await fetch("/api/login", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({username: $("username").value, password: $("password").value}),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "登录失败");
    window.location.replace("/");
  } catch (reason) {
    error.textContent = reason.message;
    error.hidden = false;
    button.disabled = false;
  }
});

checkStatus().catch(() => {
  $("login-error").textContent = "服务暂时无法响应，请确认本地服务正在运行";
  $("login-error").hidden = false;
});
