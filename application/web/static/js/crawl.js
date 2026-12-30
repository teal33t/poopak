/*
 * Crawl watcher and Seed Studio helpers.
 *
 * Watcher: polls the batch status JSON while a batch is active and updates
 * counters, progress bars, the log tail, depth histogram, recent pages and
 * hosts in place. Polling (rather than SSE) keeps gunicorn's small thread pool
 * free for regular requests on this 2-vCPU host.
 *
 * Seed Studio: keeps the override placeholders in sync with the chosen
 * coverage preset and collects unticked preview rows into the hidden
 * `excluded` field before a commit.
 */
(function () {
  "use strict";

  function getPath(obj, path) {
    var parts = String(path).split(".");
    var current = obj;
    for (var i = 0; i < parts.length; i += 1) {
      if (current === null || current === undefined) return undefined;
      current = current[parts[i]];
    }
    return current;
  }

  function fmtDuration(seconds) {
    var total = Math.max(0, Math.round(Number(seconds) || 0));
    var hours = Math.floor(total / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    var secs = total % 60;
    if (hours > 0) return hours + "h " + String(minutes).padStart(2, "0") + "m";
    if (minutes > 0) return minutes + "m " + String(secs).padStart(2, "0") + "s";
    return secs + "s";
  }

  function fmtValue(value, format) {
    if (format === "duration") return fmtDuration(value);
    if (format === "percent") return (Number(value) || 0).toFixed(1) + "%";
    if (value === null || value === undefined || value === "") return "—";
    if (typeof value === "number") return value.toLocaleString("en-US");
    return String(value);
  }

  function cell(text, className) {
    var td = document.createElement("td");
    if (className) td.className = className;
    td.textContent = text === null || text === undefined || text === "" ? "—" : String(text);
    return td;
  }

  /* ---------------------------------------------------------------- watcher */

  var root = document.getElementById("watcher");
  if (root) {
    var statusUrl = root.getAttribute("data-watch");
    var activeStatuses = ["queued", "running", "paused"];
    var timer = null;
    var failures = 0;
    var previousStatus = root.getAttribute("data-status");
    var terminalMessages = {
      completed: ["Batch completed", "success"],
      failed: ["Batch failed — open the watcher for the error", "danger"],
      budget_exhausted: ["Batch stopped at its budget", "warning"],
      cancelled: ["Batch cancelled", "warning"]
    };

    var updatePill = function (status) {
      var pill = document.getElementById("batch-status-pill");
      if (!pill) return;
      var map = {
        running: ["status-pill--info", "running"],
        completed: ["status-pill--ok", "completed"],
        paused: ["status-pill--warn", "paused"],
        failed: ["status-pill--danger", "failed"],
        budget_exhausted: ["status-pill--warn", "budget exhausted"],
        cancelled: ["status-pill--muted", "cancelled"],
        queued: ["status-pill--info", "queued"]
      };
      var entry = map[status] || ["status-pill--muted", status || "unknown"];
      pill.className = "status-pill " + entry[0];
      pill.textContent = "";
      var dot = document.createElement("span");
      dot.className = "status-dot";
      pill.appendChild(dot);
      pill.appendChild(document.createTextNode(entry[1]));
    };

    var renderLog = function (lines) {
      var el = document.getElementById("log-tail");
      if (!el) return;
      var atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 24;
      var text = (lines || []).join("\n");
      if (el.textContent !== text) {
        el.textContent = text;
        if (atBottom) el.scrollTop = el.scrollHeight;
      }
    };

    var renderRecent = function (jobs) {
      var body = document.getElementById("recent-jobs");
      if (!body) return;
      body.textContent = "";
      (jobs || []).forEach(function (job) {
        var tr = document.createElement("tr");
        var urlCell = document.createElement("td");
        urlCell.className = "recent-url";
        var code = document.createElement("code");
        code.className = "mono-url";
        code.textContent = job.url || "";
        code.title = job.url || "";
        urlCell.appendChild(code);
        tr.appendChild(urlCell);
        var outcome = (job.http_status ? String(job.http_status) + " " : "") + (job.status || "");
        tr.appendChild(cell(outcome, "mono-sm recent-outcome"));
        tr.appendChild(cell(job.depth, "mono-sm recent-depth"));
        tr.appendChild(cell(job.links_found, "mono-sm recent-links"));
        tr.appendChild(cell(job.total_ms === null || job.total_ms === undefined ? null : job.total_ms + " ms", "mono-sm recent-time"));
        tr.appendChild(cell(job.error || job.reason || "", "recent-detail"));
        body.appendChild(tr);
      });
    };

    var renderHosts = function (hosts) {
      var list = document.getElementById("host-list");
      if (!list) return;
      list.textContent = "";
      (hosts || []).forEach(function (host) {
        var row = document.createElement("div");
        row.className = "host-row";
        var top = document.createElement("div");
        top.className = "host-row__top";
        var name = document.createElement("code");
        name.className = "host-name";
        name.textContent = host.host || "";
        top.appendChild(name);
        if (host.new_host) {
          var badge = document.createElement("span");
          badge.className = "badge-new";
          badge.textContent = "new";
          top.appendChild(badge);
        }
        var pill = document.createElement("span");
        pill.className = host.down ? "status-pill status-pill--danger" : "status-pill status-pill--ok";
        var dot = document.createElement("span");
        dot.className = "status-dot";
        pill.appendChild(dot);
        pill.appendChild(document.createTextNode(host.down ? "down" : "ok"));
        top.appendChild(pill);
        row.appendChild(top);
        var meta = document.createElement("div");
        meta.className = "host-row__meta";
        [
          ["done", host.done],
          ["failed", host.failed],
          ["reserved", host.queued],
        ].forEach(function (pair) {
          var span = document.createElement("span");
          span.appendChild(document.createTextNode(pair[0] + " "));
          var strong = document.createElement("strong");
          strong.textContent = String(pair[1] == null ? 0 : pair[1]);
          span.appendChild(strong);
          meta.appendChild(span);
        });
        row.appendChild(meta);
        list.appendChild(row);
      });
    };

    var renderDepth = function (rows) {
      var container = document.getElementById("depth-bars");
      if (!container) return;
      container.textContent = "";
      var max = 1;
      (rows || []).forEach(function (row) { if (row.count > max) max = row.count; });
      (rows || []).forEach(function (row) {
        var line = document.createElement("div");
        line.className = "depth-bars__row";
        var label = document.createElement("span");
        label.className = "mono-sm";
        label.textContent = "d" + row.depth;
        var track = document.createElement("div");
        track.className = "depth-bars__track";
        var fill = document.createElement("div");
        fill.className = "depth-bars__fill";
        fill.style.width = Math.max(2, Math.round((row.count / max) * 100)) + "%";
        track.appendChild(fill);
        var count = document.createElement("span");
        count.className = "depth-bars__count";
        count.textContent = String(row.count);
        line.appendChild(label);
        line.appendChild(track);
        line.appendChild(count);
        container.appendChild(line);
      });
    };

    var apply = function (data) {
      document.querySelectorAll("[data-live]").forEach(function (el) {
        var value = getPath(data, el.getAttribute("data-live"));
        el.textContent = fmtValue(value, el.getAttribute("data-fmt"));
      });
      document.querySelectorAll("[data-live-stat]").forEach(function (el) {
        var value = getPath(data, el.getAttribute("data-live-stat"));
        el.textContent = fmtValue(value);
      });
      document.querySelectorAll("[data-live-bar]").forEach(function (el) {
        var value = Number(getPath(data, el.getAttribute("data-live-bar")) || 0);
        el.style.width = Math.max(0, Math.min(100, value)) + "%";
      });
      if (previousStatus !== data.status) {
        if (activeStatuses.indexOf(previousStatus) !== -1 && activeStatuses.indexOf(data.status) === -1 && terminalMessages[data.status] && window.poopakToast) {
          window.poopakToast(terminalMessages[data.status][0], terminalMessages[data.status][1]);
        }
        previousStatus = data.status;
      }
      updatePill(data.status);
      renderLog(data.log);
      renderRecent(data.recent_jobs);
      renderHosts(data.hosts);
      renderDepth(data.depth);
      var dot = document.getElementById("live-dot");
      if (dot) dot.className = "live-dot" + (activeStatuses.indexOf(data.status) !== -1 ? " live-dot--on" : "");
      root.setAttribute("data-status", data.status);
    };

    var schedule = function (delay) {
      clearTimeout(timer);
      timer = setTimeout(poll, delay);
    };

    var poll = function () {
      if (document.hidden) {
        schedule(5000);
        return;
      }
      fetch(statusUrl, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (response) {
          if (!response.ok) throw new Error("HTTP " + response.status);
          return response.json();
        })
        .then(function (data) {
          failures = 0;
          apply(data);
          if (activeStatuses.indexOf(data.status) !== -1) schedule(2000);
        })
        .catch(function () {
          failures += 1;
          schedule(Math.min(15000, 2000 * failures));
        });
    };

    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) schedule(300);
    });

    var dot = document.getElementById("live-dot");
    if (dot && activeStatuses.indexOf(root.getAttribute("data-status")) !== -1) {
      dot.classList.add("live-dot--on");
      schedule(1200);
    }
  }

  /* ----------------------------------------------------------- seed studio */

  var form = document.getElementById("seed-form");
  if (form) {
    var presetData = {};
    var presetJson = document.getElementById("preset-data");
    if (presetJson) {
      try {
        presetData = JSON.parse(presetJson.textContent || "{}");
      } catch (error) {
        presetData = {};
      }
    }
    var defaults = {
      max_pages_per_host: 300,
      max_pages_per_batch: 0,
      max_duration_hours: 72,
      concurrency_total: 12,
      concurrency_per_host: 2,
      request_timeout: 30,
      per_host_delay_ms: 1000
    };
    var overrideNames = Object.keys(defaults);
    var presetSelect = document.getElementById("preset");

    var describePreset = function (values) {
      var batchBudget = Number(values.max_pages_per_batch) > 0
        ? Number(values.max_pages_per_batch).toLocaleString("en-US") + " pages/batch"
        : "unlimited pages/batch";
      return (
        "Preset: " + values.max_pages_per_host + " pages/host · " +
        batchBudget + " · " +
        values.max_duration_hours + "h budget · " +
        values.concurrency_total + " concurrent (" + values.concurrency_per_host + " per host) · " +
        (values.per_host_delay_ms / 1000).toFixed(1) + "s delay per host · timeout " +
        values.request_timeout + "s."
      );
    };

    var applyPreset = function () {
      if (!presetSelect) return;
      var values = {};
      overrideNames.forEach(function (name) { values[name] = defaults[name]; });
      var presetValue = presetSelect.value;
      var preset = presetData[presetValue] || {};
      Object.keys(preset).forEach(function (key) {
        if (overrideNames.indexOf(key) !== -1) values[key] = preset[key];
      });
      overrideNames.forEach(function (name) {
        var input = document.getElementById(name);
        if (!input) return;
        if (name === "max_pages_per_batch" && !Number(values[name])) {
          input.placeholder = "0 = unlimited";
        } else {
          input.placeholder = String(values[name]);
        }
      });
      var info = document.getElementById("preset-info");
      if (info) {
        var text = info.querySelector("p");
        if (text) text.textContent = describePreset(values);
      }
    };
    if (presetSelect) {
      presetSelect.addEventListener("change", applyPreset);
      applyPreset();
    }

    var submitting = false;
    form.addEventListener("submit", function (event) {
      if (submitting) {
        event.preventDefault();
        return;
      }
      var submitter = event.submitter || document.activeElement;
      if (!submitter || (submitter.name !== "commit" && submitter.name !== "preview")) return;
      var isCommit = submitter.name === "commit";
      if (isCommit) {
        var excluded = [];
        document.querySelectorAll("input[name=include_row]").forEach(function (box) {
          if (!box.checked) excluded.push(box.value);
        });
        var hidden = document.getElementById("seed-excluded");
        if (hidden) hidden.value = JSON.stringify(excluded);
      }
      submitting = true;
      form.querySelectorAll("input[type=submit], button[type=submit]").forEach(function (button) {
        if (button !== submitter) button.disabled = true;
      });
      // Keep the submitter enabled so its name/value is included in the POST;
      // only change the visible label and lock it against a second click.
      var busyLabel = isCommit ? "Starting crawl…" : "Classifying…";
      if (submitter.tagName === "INPUT") submitter.value = busyLabel;
      else submitter.textContent = busyLabel;
      submitter.setAttribute("aria-busy", "true");
      submitter.style.opacity = "0.75";
      submitter.style.cursor = "progress";
      submitter.style.pointerEvents = "none";
      var status = document.getElementById("seed-submit-status");
      if (status) {
        status.textContent = isCommit
          ? "Starting crawl — queueing seeds and opening the live watcher…"
          : "Classifying seeds — nothing is queued yet…";
      }
      if (window.poopakToast) {
        window.poopakToast(
          isCommit ? "Starting crawl — queueing seeds…" : "Classifying seeds…",
          "info",
          { duration: 0 }
        );
      }
    });
  }

  /* --------------------------------------------------- confirm on submit */

  document.querySelectorAll("form[data-confirm]").forEach(function (formEl) {
    formEl.addEventListener("submit", function (event) {
      if (!window.confirm(formEl.getAttribute("data-confirm"))) event.preventDefault();
    });
  });
})();
