/* HLS to MP4 — frontend logic (real polling, no simulated progress) */
(function () {
  "use strict";

  var STORAGE_KEY = "hls2mp4:lastJob";

  var el = {
    form: document.getElementById("convert-form"),
    url: document.getElementById("url"),
    referer: document.getElementById("referer"),
    submit: document.getElementById("submit-button"),
    urlField: document.getElementById("url").closest(".field"),
    urlHelp: document.getElementById("url-help"),
    empty: document.getElementById("status-empty"),
    running: document.getElementById("status-running"),
    done: document.getElementById("status-done"),
    error: document.getElementById("status-error"),
    phase: document.getElementById("phase-label"),
    title: document.getElementById("running-title"),
    percent: document.getElementById("percent-label"),
    bar: document.getElementById("progress-bar"),
    fill: document.getElementById("progress-fill"),
    message: document.getElementById("status-message"),
    steps: document.getElementById("steps-active"),
    factSize: document.getElementById("fact-size"),
    factDuration: document.getElementById("fact-duration"),
    factResolution: document.getElementById("fact-resolution"),
    factExpiry: document.getElementById("fact-expiry"),
    link: document.getElementById("download-link"),
    copy: document.getElementById("copy-button"),
    copyFeedback: document.getElementById("copy-feedback"),
    download: document.getElementById("download-button"),
    reset: document.getElementById("reset-button"),
    retry: document.getElementById("retry-button"),
    errorTitle: document.getElementById("error-title"),
    errorMessage: document.getElementById("error-message"),
    errorCode: document.getElementById("error-code")
  };

  var state = {
    jobId: null,
    timer: null,
    polling: false,
    failures: 0,
    expiresAt: null
  };

  var STEP_BY_STATUS = {
    pending: 0,
    analyzing: 1,
    downloading: 2,
    converting: 3,
    finalizing: 4,
    completed: 5
  };

  var EMPTY_URL_HELP = "Adresse complète de la playlist, en http ou https.";

  function show(view) {
    el.empty.hidden = view !== "empty";
    el.running.hidden = view !== "running";
    el.done.hidden = view !== "done";
    el.error.hidden = view !== "error";
  }

  function setBusy(busy) {
    el.submit.disabled = busy;
    el.submit.classList.toggle("is-loading", busy);
    el.submit.querySelector(".button__label").textContent = busy ? "Conversion en cours…" : "Convertir en MP4";
    el.submit.setAttribute("aria-busy", busy ? "true" : "false");
  }

  function clearFieldError() {
    el.urlField.classList.remove("is-invalid");
    el.urlHelp.textContent = EMPTY_URL_HELP;
  }

  function validateUrl(value) {
    var trimmed = (value || "").trim();
    if (!trimmed) {
      return "Indiquez l'URL M3U8 du flux.";
    }
    var parsed;
    try {
      parsed = new URL(trimmed);
    } catch (err) {
      return "URL invalide : l'adresse doit être complète (https://…).";
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "URL invalide : seul http ou https est accepté.";
    }
    return null;
  }

  function setProgress(percent, phase, message) {
    var value = Math.max(0, Math.min(100, Number(percent) || 0));
    el.fill.style.width = value + "%";
    el.bar.setAttribute("aria-valuenow", String(Math.round(value)));
    el.percent.textContent = Math.round(value) + " %";
    if (phase) {
      el.phase.textContent = phase;
      el.title.textContent = phase;
    }
    if (message) {
      el.message.textContent = message;
    }
  }

  function renderSteps(status) {
    var index = STEP_BY_STATUS[status];
    if (typeof index !== "number") {
      return;
    }
    var items = el.steps.querySelectorAll("li");
    for (var i = 0; i < items.length; i++) {
      var step = Number(items[i].getAttribute("data-step"));
      items[i].classList.toggle("is-active", step === index + 1 && status !== "completed");
      items[i].classList.toggle("is-done", step < index + 1 || status === "completed");
    }
  }

  function formatRemaining(seconds) {
    if (seconds === null || typeof seconds === "undefined") {
      return "—";
    }
    if (seconds <= 0) {
      return "expiré";
    }
    var hours = Math.floor(seconds / 3600);
    var minutes = Math.floor((seconds % 3600) / 60);
    if (hours > 0) {
      return hours + " h " + (minutes < 10 ? "0" + minutes : minutes) + " min";
    }
    if (minutes > 0) {
      return minutes + " min";
    }
    return Math.max(1, Math.floor(seconds)) + " s";
  }

  function renderDone(data) {
    show("done");
    setBusy(false);
    stopPolling();
    el.factSize.textContent = data.file_size_label || "—";
    el.factDuration.textContent = data.duration_label || "—";
    el.factResolution.textContent = data.resolution || "—";
    state.expiresAt = data.expires_at ? Date.parse(data.expires_at) : null;
    updateExpiry(data.expires_in);
    if (data.download_url) {
      el.link.value = data.download_url;
      el.download.href = data.download_url;
    } else {
      el.link.value = "";
      el.download.href = "#";
    }
    el.copyFeedback.textContent = "";
  }

  function updateExpiry(fallbackSeconds) {
    var seconds = fallbackSeconds;
    if (state.expiresAt) {
      seconds = Math.round((state.expiresAt - Date.now()) / 1000);
    }
    el.factExpiry.textContent = seconds === null || typeof seconds === "undefined"
      ? "—"
      : formatRemaining(seconds);
  }

  function renderError(code, message) {
    show("error");
    setBusy(false);
    stopPolling();
    el.errorCode.textContent = code || "unknown";
    el.errorMessage.textContent = message || "Une erreur est survenue.";
    el.errorTitle.textContent = code === "link_expired"
      ? "Lien expiré"
      : "La conversion a échoué";
    clearJob();
  }

  function rememberJob(id) {
    state.jobId = id;
    try {
      sessionStorage.setItem(STORAGE_KEY, id);
    } catch (err) {
      /* private mode: ignore */
    }
  }

  function clearJob() {
    state.jobId = null;
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch (err) {
      /* ignore */
    }
  }

  function stopPolling() {
    if (state.timer) {
      clearTimeout(state.timer);
      state.timer = null;
    }
    state.polling = false;
  }

  function applyStatus(data) {
    state.failures = 0;
    if (data.status === "completed") {
      renderDone(data);
      return true;
    }
    if (data.status === "error") {
      var error = data.error || {};
      renderError(error.code || "conversion_failed", error.message || data.message);
      return true;
    }
    if (data.status === "expired") {
      renderError("link_expired", "Ce lien a expiré. Les fichiers sont supprimés après 6 heures.");
      return true;
    }
    show("running");
    setProgress(data.progress, data.phase, data.message);
    renderSteps(data.status);
    if (data.status === "pending") {
      setBusy(true);
    }
    return false;
  }

  function poll() {
    if (!state.jobId || state.polling) {
      return;
    }
    state.polling = true;
    var id = state.jobId;
    fetch("/api/status/" + encodeURIComponent(id), {
      headers: { "Accept": "application/json" },
      cache: "no-store"
    })
      .then(function (response) {
        return response.json().catch(function () { return {}; }).then(function (body) {
          return { status: response.status, ok: response.ok, body: body };
        });
      })
      .then(function (result) {
        state.polling = false;
        if (state.jobId !== id) {
          return;
        }
        if (result.status === 200 && result.ok) {
          var finished = applyStatus(result.body);
          if (!finished) {
            scheduleNext();
          }
          return;
        }
        var error = (result.body && result.body.error) || {};
        if (result.status === 404) {
          clearJob();
          renderError("not_found", error.message || "Conversion introuvable.");
          return;
        }
        if (result.status === 410) {
          clearJob();
          renderError("link_expired", error.message || "Ce lien a expiré.");
          return;
        }
        renderError(error.code || "server_error", error.message || "Le serveur a renvoyé une erreur.");
      })
      .catch(function () {
        state.polling = false;
        state.failures += 1;
        if (state.failures >= 6) {
          renderError("network_error", "Connexion perdue avec le serveur. Réessayez.");
          return;
        }
        scheduleNext(2500);
      });
  }

  function scheduleNext(delay) {
    if (state.timer) {
      clearTimeout(state.timer);
    }
    state.timer = setTimeout(poll, delay || 900);
  }

  function startConversion(event) {
    event.preventDefault();
    clearFieldError();
    var problem = validateUrl(el.url.value);
    if (problem) {
      el.urlField.classList.add("is-invalid");
      el.urlHelp.textContent = problem;
      el.url.focus();
      return;
    }

    stopPolling();
    clearJob();
    setBusy(true);
    show("running");
    setProgress(0, "Analyse du flux", "Envoi de la demande au serveur…");
    renderSteps("analyzing");

    var payload = { url: el.url.value.trim() };
    var referer = el.referer.value.trim();
    if (referer) {
      payload.referer = referer;
    }

    fetch("/api/convert", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(payload)
    })
      .then(function (response) {
        return response.json().catch(function () { return {}; }).then(function (body) {
          return { status: response.status, ok: response.ok, body: body };
        });
      })
      .then(function (result) {
        if (!result.ok) {
          var error = (result.body && result.body.error) || {};
          renderError(error.code || "request_failed", error.message || "La demande a échoué.");
          return;
        }
        rememberJob(result.body.id);
        applyStatus(result.body);
        scheduleNext(400);
      })
      .catch(function () {
        renderError("network_error", "Le serveur est injoignable. Vérifiez votre connexion.");
      });
  }

  function reset() {
    stopPolling();
    clearJob();
    state.expiresAt = null;
    setBusy(false);
    show("empty");
    el.copyFeedback.textContent = "";
    el.url.focus();
  }

  function copyLink() {
    var value = el.link.value;
    if (!value) {
      return;
    }
    var done = function () {
      el.copyFeedback.textContent = "Lien copié dans le presse-papiers.";
      setTimeout(function () {
        el.copyFeedback.textContent = "";
      }, 4000);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(value).then(done).catch(function () {
        legacyCopy(value, done);
      });
    } else {
      legacyCopy(value, done);
    }
  }

  function legacyCopy(value, done) {
    try {
      el.link.removeAttribute("readonly");
      el.link.select();
      el.link.setSelectionRange(0, value.length);
      var success = document.execCommand("copy");
      el.link.setAttribute("readonly", "readonly");
      window.getSelection().removeAllRanges();
      if (success) {
        done();
      } else {
        el.copyFeedback.textContent = "Copie impossible : sélectionnez le lien manuellement.";
      }
    } catch (err) {
      el.copyFeedback.textContent = "Copie impossible : sélectionnez le lien manuellement.";
    }
  }

  function resume() {
    var saved = null;
    try {
      saved = sessionStorage.getItem(STORAGE_KEY);
    } catch (err) {
      saved = null;
    }
    if (!saved) {
      show("empty");
      return;
    }
    state.jobId = saved;
    setBusy(true);
    show("running");
    setProgress(0, "Reprise du suivi", "Récupération de l'état de la conversion…");
    poll();
  }

  el.form.addEventListener("submit", startConversion);
  el.url.addEventListener("input", clearFieldError);
  el.copy.addEventListener("click", copyLink);
  el.reset.addEventListener("click", reset);
  el.retry.addEventListener("click", function () {
    show("empty");
    el.form.requestSubmit ? el.form.requestSubmit() : startConversion(new Event("submit"));
  });
  el.download.addEventListener("click", function () {
    el.copyFeedback.textContent = "";
  });

  window.setInterval(function () {
    if (!el.done.hidden) {
      updateExpiry();
    }
  }, 30000);

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && state.jobId && el.running.hidden === false && !state.polling) {
      poll();
    }
  });

  resume();
})();
