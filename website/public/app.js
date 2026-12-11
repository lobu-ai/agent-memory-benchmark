/* Agent Memory Benchmark — static leaderboard renderer.
 * Loads data.json (produced by build-data.mjs) and renders a ClickBench-style
 * sortable leaderboard. Selectors pick a (benchmark, answerer model) run;
 * a subtle color scale highlights answer scores across systems.
 * Plain vanilla JS, no dependencies, no CDN. */

(function () {
  "use strict";

  // ---- Column definitions ----------------------------------------------
  // key: metric key on system.summary
  // fmt: value -> display string
  const COLUMNS = [
    {
      key: "answerAccuracy",
      label: "Answer accuracy",
      fmt: pct,
    },
    {
      key: "retrievalRecall",
      label: "Source recall",
      fmt: pct,
    },
    {
      key: "citationRecall",
      label: "Citation recall",
      fmt: pct,
    },
    {
      key: "ingestSeconds",
      label: "Ingest time",
      rel: true,
      fmt: secs,
    },
    {
      key: "averageLatencyMs",
      label: "Avg latency",
      rel: true,
      fmt: ms,
    },
    {
      key: "averageContextTokensApprox",
      label: "Avg context tok.",
      rel: true,
      fmt: tokens,
    },
  ];

  // ---- App state --------------------------------------------------------
  const state = {
    data: null,
    suiteId: null,
    answererModel: null,
    judge: null,
    sortKey: "answerAccuracy",
    sortDir: "desc",
  };
  const PRODUCT_REPLAY_SUITE_ID = "longmemeval-oracle-shared-replay-15";

  // ---- Formatters -------------------------------------------------------
  function pct(v) {
    if (v == null) return null;
    return (v * 100).toFixed(1) + "%";
  }
  function ms(v) {
    if (v == null) return null;
    if (v >= 1000) return (v / 1000).toFixed(2) + " s";
    return v.toFixed(1) + " ms";
  }
  function tokens(v) {
    if (v == null) return null;
    return Math.round(v).toLocaleString("en-US");
  }
  function secs(v) {
    if (v == null) return null;
    if (v >= 60) return (v / 60).toFixed(1) + " min";
    if (v >= 1) return v.toFixed(1) + " s";
    return (v * 1000).toFixed(0) + " ms";
  }
  function modelLabel(id) {
    return { "opencode-go/deepseek-v4.1-flash": "DeepSeek V4.1 Flash", "openai-codex/gpt-5.6-luna": "GPT-5.6 Luna" }[id] ?? id;
  }
  // ClickBench-style relative multiplier vs the best (lowest) value in a column.
  function relMultiplier(systems, key) {
    const vals = systems
      .map((s) => s.summary && s.summary[key])
      .filter((x) => typeof x === "number" && isFinite(x) && x > 0);
    if (!vals.length) return () => null;
    const best = Math.min(...vals);
    return (v) =>
      typeof v === "number" && isFinite(v) && best > 0
        ? (v / best).toFixed(2) + "×"
        : null;
  }

  // ---- Data lookup ------------------------------------------------------
  function findRun(suiteId, answererModel, judge) {
    if (!state.data) return null;
    return (
      state.data.runs.find(
        (r) =>
          r.suiteId === suiteId &&
          r.answererModel === answererModel &&
          r.judge === judge
      ) || null
    );
  }

  // Models available for the currently selected benchmark.
  function modelsForSuite(suiteId) {
    const set = new Set();
    for (const r of state.data.runs) {
      if (r.suiteId === suiteId && r.answererModel) set.add(r.answererModel);
    }
    return [...set].sort();
  }

  // Judges available for the current (benchmark, model), in data.judges order.
  function judgesForRun(suiteId, answererModel) {
    const present = new Set();
    for (const r of state.data.runs) {
      if (r.suiteId === suiteId && r.answererModel === answererModel) {
        present.add(r.judge);
      }
    }
    return (state.data.judges || []).filter((j) => present.has(j.judgeId));
  }

  function judgeMeta(judgeId) {
    return (state.data.judges || []).find((j) => j.judgeId === judgeId) || null;
  }

  // ---- Rendering --------------------------------------------------------
  function render() {
    renderControls();
    renderBoard();
    renderFooter();
    renderReproduce();
  }

  function renderControls() {
    const benchEl = document.getElementById("benchmark-select");
    const modelEl = document.getElementById("model-pills");
    const judgeEl = document.getElementById("judge-pills");

    for (const link of document.querySelectorAll("[data-benchmark]")) {
      const key = link.dataset.benchmark;
      if (state.suiteId.startsWith(key)) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }

    if (!benchEl.options.length) {
      for (const b of state.data.benchmarks) {
        benchEl.add(new Option(b.suiteLabel, b.suiteId));
      }
      benchEl.addEventListener("change", () => {
        state.suiteId = benchEl.value;
        applySelection();
      });
    }
    benchEl.value = state.suiteId;

    // Model pills (scoped to current benchmark).
    modelEl.innerHTML = "";
    const models = modelsForSuite(state.suiteId);
    for (const m of models) {
      const btn = pillButton(modelLabel(m), m === state.answererModel, () => {
        state.answererModel = m;
        applySelection();
      });
      modelEl.appendChild(btn);
    }

    // Judge pills (scoped to current benchmark + model).
    judgeEl.innerHTML = "";
    for (const j of judgesForRun(state.suiteId, state.answererModel)) {
      const btn = pillButton(j.judgeLabel, j.judgeId === state.judge, () => {
        state.judge = j.judgeId;
        applySelection();
      });
      judgeEl.appendChild(btn);
    }
  }

  function applySelection() {
    const models = modelsForSuite(state.suiteId);
    if (!models.includes(state.answererModel)) state.answererModel = models[0] ?? null;
    resetJudgeForRun();
    state.sortKey = "answerAccuracy";
    state.sortDir = "desc";
    const url = new URL(window.location.href);
    url.searchParams.set("benchmark", state.suiteId);
    for (const [key, value] of [["answerer", state.answererModel], ["judge", state.judge]]) {
      if (value) url.searchParams.set(key, value);
      else url.searchParams.delete(key);
    }
    history.replaceState(null, "", url);
    render();
  }

  function pillButton(text, pressed, onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pill";
    btn.textContent = text;
    btn.setAttribute("aria-pressed", pressed ? "true" : "false");
    btn.addEventListener("click", onClick);
    return btn;
  }

  // Keep the selected judge valid for the (benchmark, model) pair.
  function resetJudgeForRun() {
    const judges = judgesForRun(state.suiteId, state.answererModel);
    if (!judges.some((j) => j.judgeId === state.judge)) {
      state.judge = judges[0] ? judges[0].judgeId : null;
    }
  }

  function systemHeader(system) {
    const cell = document.createElement("th");
    cell.scope = "row";
    cell.className = "col-system";
    const label = system.systemLabel || system.systemId;
    const legacy = label.match(/^(.+) \((self-hosted|cloud)(?: ([^)]+))?\)$/i);
    const mode = system.mode || legacy?.[2];
    const version = system.version || legacy?.[3];
    cell.textContent = legacy?.[1] ?? label;
    const details = [
      system.method,
      ({ "self-hosted": "Self-hosted", cloud: "Cloud" })[mode] ?? mode,
      version && (/^\d/.test(version) ? "v" + version : version),
    ].filter(Boolean);
    if (details.length) {
      const note = document.createElement("span");
      note.className = "system-details";
      note.textContent = details.join(" · ");
      cell.appendChild(note);
    }
    return cell;
  }

  function renderBoard() {
    const board = document.getElementById("board");
    board.setAttribute("aria-busy", "false");
    board.innerHTML = "";

    const run = findRun(state.suiteId, state.answererModel, state.judge);
    if (!run) {
      board.innerHTML =
        '<div class="empty-state">No results for this benchmark and model yet.</div>';
      return;
    }

    const heading = document.createElement("h2");
    heading.className = "run-title";
    heading.textContent = run.suiteLabel;
    board.appendChild(heading);

    const caption = document.createElement("p");
    caption.className = "run-caption";
    const parts = [];
    if (run.fullQuestionCount != null) parts.push(`${run.questionCount} of ${run.fullQuestionCount} tests`);
    else if (run.questionCount != null) parts.push(`${run.questionCount} questions`);
    if (run.trials != null) parts.push(`${run.trials} ${run.trials === 1 ? "trial" : "trials"}`);
    if (run.topK != null) parts.push(`Top ${run.topK} results`);
    caption.textContent = parts.join(" · ");
    if (parts.length) board.appendChild(caption);
    if (run.scope) {
      const note = document.createElement("p");
      note.className = "run-scope";
      note.textContent = run.scope + " ";
      const report = document.createElement("a");
      report.href = run.reportUrl;
      report.textContent = "Run details";
      note.appendChild(report);
      board.appendChild(note);
    }

    // Same-family (self-grading) warning: the judge is the same model family as
    // the answerer, so these scores may be lenient. Cross-family judges are the
    // trustworthy headline; this cell is a leniency reference.
    if (run.selfJudged) {
      const warn = document.createElement("p");
      warn.className = "self-judge-warn";
      warn.innerHTML =
        `⚠ <strong>Same-family judge:</strong> ${escapeHtml(
          modelLabel(run.answererModel)
        )} answered and ${escapeHtml(
          modelLabel(run.judge)
        )} judged — same model family, so these scores may be self-graded high. ` +
        `Prefer a cross-family judge for the headline number.`;
      board.appendChild(warn);
    }

    if (run.systems.length === 0) {
      const note = document.createElement("div");
      note.className = "empty-state";
      note.textContent = "This run has no system results.";
      board.appendChild(note);
      return;
    }

    // Sort.
    const systems = sortSystems(run.systems);
    const columns = run.scope
      ? COLUMNS.filter((col) => systems.some((system) => system.summary[col.key] != null))
      : COLUMNS;

    const relFns = {};
    for (const col of columns)
      if (col.rel) relFns[col.key] = relMultiplier(systems, col.key);

    // Build table.
    const scroll = document.createElement("div");
    scroll.className = "table-scroll";
    const table = document.createElement("table");
    table.className = "leaderboard";
    table.setAttribute("aria-label", run.suiteLabel);

    // Head.
    const thead = document.createElement("thead");
    const hrow = document.createElement("tr");
    hrow.appendChild(headCell("System", "system", "col-system"));
    for (const col of columns) {
      const label = run.suiteId.startsWith("dolphinbench")
        ? ({ answerAccuracy: "Tests passed", retrievalRecall: "Mean source recall" }[col.key] ?? col.label)
        : col.label;
      hrow.appendChild(headCell(label, col.key, "num"));
    }
    thead.appendChild(hrow);
    table.appendChild(thead);

    // Body.
    const tbody = document.createElement("tbody");
    for (const s of systems) {
      const tr = document.createElement("tr");

      tr.appendChild(systemHeader(s));

      for (const col of columns) {
        const td = document.createElement("td");
        td.className = "num";
        const v = s.summary[col.key];
        const disp = col.fmt(v);
        if (disp == null) {
          td.classList.add("na");
          td.textContent = "—";
        } else {
          td.textContent = disp;
          if (col.key === "answerAccuracy") {
            td.classList.add("answer-score");
            td.style.setProperty("--score-tint", `${Math.round(v * 13)}%`);
            if (s.summary.passedCount != null) {
              const count = document.createElement("span");
              count.className = "score-count";
              count.textContent = `${s.summary.passedCount}/${s.summary.questionCount}`;
              td.appendChild(count);
            }
          }
          // ClickBench-style relative multiplier vs the best in the column
          // (1.00× = fastest/cheapest), shown under the absolute value.
          if (col.rel && relFns[col.key]) {
            const rel = relFns[col.key](v);
            if (rel) {
              const mult = document.createElement("span");
              mult.className = "rel-mult";
              mult.textContent = " " + rel;
              td.appendChild(mult);
            }
          }
          // Multi-trial Answer %: show the per-trial range under the mean so a
          // single point can't be over-read (single-trial swings ~±14 points).
          if (
            col.key === "answerAccuracy" &&
            s.accuracySpread &&
            s.accuracySpread.n > 1
          ) {
            const sp = s.accuracySpread;
            const range = document.createElement("span");
            range.className = "spread";
            range.textContent = ` ${(sp.min * 100).toFixed(0)}–${(
              sp.max * 100
            ).toFixed(0)}%`;
            range.title = `${sp.n} trials · mean ${(sp.mean * 100).toFixed(
              1
            )}% · σ ${(sp.stdev * 100).toFixed(1)}pp`;
            td.appendChild(range);
          }
        }
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    scroll.appendChild(table);
    board.appendChild(scroll);
    if (run.caseIds) board.appendChild(caseBreakdown(run, systems));

    // Per-judge footnote (quota caveat / self-grading caveat).
    const meta = judgeMeta(run.judge);
    if (meta && meta.note) {
      const note = document.createElement("p");
      note.className = "muted judge-note";
      note.textContent = "⚠ " + meta.note;
      board.appendChild(note);
    }
  }

  function caseBreakdown(run, systems) {
    const details = document.createElement("details");
    details.className = "case-breakdown";
    const summary = document.createElement("summary");
    summary.textContent = `Per-test verdicts (${run.caseIds.length})`;
    details.appendChild(summary);

    const actions = document.createElement("div");
    actions.className = "case-actions";
    const label = document.createElement("label");
    const filter = document.createElement("input");
    filter.type = "checkbox";
    label.append(filter, " Show disagreements only");
    const evidence = document.createElement("a");
    evidence.href = run.verdictsUrl;
    evidence.textContent = "View verdict JSON";
    actions.append(label, evidence);
    details.appendChild(actions);

    const scroll = document.createElement("div");
    scroll.className = "table-scroll";
    const table = document.createElement("table");
    table.className = "verdicts";
    table.setAttribute("aria-label", "Per-test verdicts");
    const header = table.createTHead().insertRow();
    for (const label of ["Test", ...systems.map((system) =>
      system.method ? `${system.systemLabel} · ${system.method}` : system.systemLabel)]) {
      const cell = document.createElement("th");
      cell.scope = "col";
      cell.textContent = label;
      header.appendChild(cell);
    }
    const body = table.createTBody();
    const rows = run.caseIds.map((id, index) => {
      const row = body.insertRow();
      const name = document.createElement("th");
      name.scope = "row";
      name.textContent = id;
      row.appendChild(name);
      const verdicts = systems.map((system) => system.verdicts[index]);
      for (const passed of verdicts) {
        const cell = row.insertCell();
        cell.textContent = passed ? "Pass" : "Fail";
        cell.className = passed ? "verdict-pass" : "verdict-fail";
      }
      return { row, disagrees: verdicts.includes(true) && verdicts.includes(false) };
    });
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "The systems agreed on every test.";
    empty.hidden = true;
    filter.addEventListener("change", () => {
      for (const { row, disagrees } of rows) row.hidden = filter.checked && !disagrees;
      scroll.hidden = filter.checked && rows.every(({ disagrees }) => !disagrees);
      empty.hidden = !scroll.hidden;
    });
    scroll.appendChild(table);
    details.append(scroll, empty);
    return details;
  }

  function headCell(label, sortKey, cls) {
    const th = document.createElement("th");
    th.scope = "col";
    th.className = cls;
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.className = "sort-button";
    button.dataset.sortKey = sortKey;
    const arrow = document.createElement("span");
    arrow.className = "sort-arrow";
    arrow.setAttribute("aria-hidden", "true");
    button.appendChild(arrow);
    th.appendChild(button);

    if (state.sortKey === sortKey) {
      th.setAttribute(
        "aria-sort",
        state.sortDir === "asc" ? "ascending" : "descending"
      );
    }
    button.addEventListener("click", () => {
      if (state.sortKey === sortKey) {
        state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
      } else {
        state.sortKey = sortKey;
        // Default direction: name asc, metrics desc.
        state.sortDir = sortKey === "system" ? "asc" : "desc";
      }
      renderBoard();
      document.querySelector(`[data-sort-key="${sortKey}"]`)?.focus({ preventScroll: true });
    });
    return th;
  }

  function sortSystems(systems) {
    const key = state.sortKey;
    const dir = state.sortDir === "asc" ? 1 : -1;
    const copy = systems.slice();
    copy.sort((a, b) => {
      if (key === "system") {
        const av = a.systemLabel.toLowerCase();
        const bv = b.systemLabel.toLowerCase();
        return av < bv ? -dir : av > bv ? dir : 0;
      }
      const av = a.summary[key];
      const bv = b.summary[key];
      // Nulls always sort last regardless of direction.
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      return (av - bv) * dir;
    });
    return copy;
  }

  function renderReproduce() {
    const el = document.getElementById("reproduce-cmd");
    if (!el) return;
    const run = findRun(state.suiteId, state.answererModel, state.judge);
    if (run?.reproduceUrl) {
      const link = document.createElement("a");
      link.href = run.reproduceUrl;
      link.textContent = "Reproduction instructions";
      el.replaceChildren(link);
      return;
    }
    const suite = state.suiteId || "longmemeval-oracle-10";
    el.textContent = `bun run scripts/run.ts --config configs/${suite}.all.json`;
  }

  function renderFooter() {
    const el = document.getElementById("footer-meta");
    const run = findRun(state.suiteId, state.answererModel, state.judge);
    const bits = [];
    if (run && run.generatedAt) {
      const d = new Date(run.generatedAt);
      bits.push(
        `Run generated ${isNaN(d) ? run.generatedAt : d.toUTCString()}`
      );
    }
    if (state.data && state.data.builtAt) {
      const d = new Date(state.data.builtAt);
      bits.push(
        `data built ${isNaN(d) ? state.data.builtAt : d.toUTCString()}`
      );
    }
    el.textContent = bits.join(" · ");
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");
  }

  // ---- Boot -------------------------------------------------------------
  function boot(data) {
    state.data = data;
    if (!data.runs || data.runs.length === 0) {
      document.getElementById("board").innerHTML =
        '<div class="empty-state">No benchmark results yet. Run a suite and rebuild <code>data.json</code>.</div>';
      return;
    }
    const params = new URLSearchParams(window.location.search);
    const requested = params.get("benchmark");
    const featured = {
      dolphinbench: data.featuredDolphin,
      longmemeval: data.featuredLongMemEval ?? PRODUCT_REPLAY_SUITE_ID,
    };
    const suiteId = Object.hasOwn(featured, requested) ? featured[requested] : requested;
    state.suiteId = data.benchmarks.find(b => b.suiteId === suiteId)?.suiteId ?? data.benchmarks[0].suiteId;
    state.answererModel = params.get("answerer");
    state.judge = params.get("judge");
    applySelection();
  }

  fetch("./data.json?v=11")
    .then((r) => {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    })
    .then(boot)
    .catch((err) => {
      const board = document.getElementById("board");
      board.setAttribute("aria-busy", "false");
      board.innerHTML =
        '<div class="empty-state">Failed to load data.json: ' +
        escapeHtml(err.message) +
        "</div>";
    });
})();
