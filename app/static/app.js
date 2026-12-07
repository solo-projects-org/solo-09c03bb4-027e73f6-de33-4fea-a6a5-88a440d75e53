// 行道树核对工作台前端：上传（fetch + 刷新）、一键样例、发起核查、详情轮询。
(function () {
  "use strict";

  function setMessage(el, text, kind) {
    if (!el) return;
    el.textContent = text || "";
    el.className = "form-msg" + (kind ? " " + kind : "");
  }

  // ---- 上传 / 换报 ----
  document.querySelectorAll("form.upload-form").forEach(function (form) {
    var role = form.dataset.role;
    var input = form.querySelector('input[type="file"]');
    var msg = form.querySelector(".form-msg");
    var btn = form.querySelector("button[type=submit]");

    input.addEventListener("change", function () {
      if (input.files && input.files[0]) {
        setMessage(msg, "已选择：" + input.files[0].name + "（" + input.files[0].size + " 字节）", "info");
      }
    });

    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      if (!input.files || !input.files.length) {
        setMessage(msg, "请先选择文件", "err");
        return;
      }
      btn.disabled = true;
      var originalText = btn.textContent;
      btn.textContent = "上传中…";
      setMessage(msg, "正在上传并解析 " + role.toUpperCase() + " …", "info");
      try {
        var fd = new FormData();
        fd.append("file", input.files[0]);
        var resp = await fetch("/api/uploads/" + encodeURIComponent(role), {
          method: "POST",
          body: fd,
        });
        var data = await resp.json().catch(function () { return {}; });
        if (!resp.ok) {
          throw new Error(data.error || ("上传失败（HTTP " + resp.status + "）"));
        }
        setMessage(
          msg,
          data.unchanged ? "该文件与现行版本完全相同（SHA-256 一致），未产生换报" : "上传成功，页面刷新中…",
          "ok"
        );
        setTimeout(function () { window.location.reload(); }, data.unchanged ? 1200 : 600);
      } catch (err) {
        setMessage(msg, err.message, "err");
        btn.disabled = false;
        btn.textContent = originalText;
      }
    });
  });

  // ---- 一键载入样例 ----
  document.querySelectorAll("button[data-sample-kind]").forEach(function (btn) {
    btn.addEventListener("click", async function () {
      var kind = btn.dataset.sampleKind;
      var original = btn.textContent;
      btn.disabled = true;
      btn.textContent = "载入中…";
      try {
        var resp = await fetch("/api/samples/load", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind: kind }),
        });
        var data = await resp.json().catch(function () { return {}; });
        if (!resp.ok) throw new Error(data.error || "样例载入失败");
        window.location.reload();
      } catch (err) {
        alert(err.message);
        btn.disabled = false;
        btn.textContent = original;
      }
    });
  });

  // ---- 发起核查 ----
  var startBtn = document.getElementById("start-check");
  if (startBtn) {
    startBtn.addEventListener("click", async function () {
      var keySelect = document.getElementById("key-column");
      var msg = document.getElementById("check-msg");
      startBtn.disabled = true;
      var original = startBtn.textContent;
      startBtn.textContent = "正在创建核查…";
      setMessage(msg, "");
      try {
        var resp = await fetch("/api/checks", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key_column: keySelect ? keySelect.value : "" }),
        });
        var data = await resp.json().catch(function () { return {}; });
        if (!resp.ok) throw new Error(data.error || "创建核查失败");
        window.location.href = "/checks/" + data.check_id;
      } catch (err) {
        setMessage(msg, err.message, "err");
        startBtn.disabled = false;
        startBtn.textContent = original;
      }
    });
  }

  // ---- 详情页：核查进行中则轮询，完成后刷新 ----
  var detail = document.getElementById("check-detail");
  if (detail && detail.dataset.status === "running") {
    var checkId = detail.dataset.checkId;
    var tries = 0;
    var timer = setInterval(async function () {
      tries += 1;
      try {
        var resp = await fetch("/api/checks/" + encodeURIComponent(checkId));
        var data = await resp.json();
        var status = data && data.check ? data.check.status : "done";
        if (status !== "running" || tries > 600) {
          clearInterval(timer);
          window.location.reload();
        }
      } catch (_) {
        if (tries > 600) { clearInterval(timer); window.location.reload(); }
      }
    }, 800);
  }
})();
