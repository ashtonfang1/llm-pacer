/* llm-pacer landing page behaviour: copy buttons and the queue simulator. */
(function () {
  "use strict";

  /* ---------- copy buttons ---------- */

  document.querySelectorAll("[data-copy]").forEach(function (button) {
    button.addEventListener("click", function () {
      var text = button.getAttribute("data-copy") || "";
      var done = function () {
        var label = button.getAttribute("data-label") || button.textContent;
        button.setAttribute("data-label", label);
        button.textContent = "Copied";
        button.classList.add("is-done");
        window.setTimeout(function () {
          button.textContent = label;
          button.classList.remove("is-done");
        }, 1600);
      };

      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, function () { legacyCopy(text); done(); });
      } else {
        legacyCopy(text);
        done();
      }
    });
  });

  function legacyCopy(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    document.body.appendChild(area);
    area.select();
    try { document.execCommand("copy"); } catch (error) { /* clipboard unavailable */ }
    document.body.removeChild(area);
  }

  /* ---------- queue simulator ---------- */

  var sim = document.getElementById("sim");
  if (!sim) return;

  var queueEl = document.getElementById("sim-queue");
  var flightEl = document.getElementById("sim-flight");
  var admittedEl = document.getElementById("sim-admitted");
  var beatsEl = document.getElementById("sim-beats");
  var statusEl = document.getElementById("sim-status");
  var runButton = document.getElementById("sim-run");
  var resetButton = document.getElementById("sim-reset");
  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  var TOTAL = 6;
  var ADMIT_MS = 850;
  var FLIGHT_MS = 520;
  var BEAT_MS = 900;

  var admitted = 0;
  var beats = 0;
  var running = false;
  var admitTimer = null;
  var beatTimer = null;
  var timeouts = [];

  /* Every delayed callback is owned here, so Reset can never leave a stale
     `finish` from the previous run behind to stop the next one. */
  function later(fn, ms) {
    timeouts.push(window.setTimeout(fn, ms));
  }

  function stopAll() {
    if (admitTimer) { window.clearInterval(admitTimer); admitTimer = null; }
    if (beatTimer) { window.clearInterval(beatTimer); beatTimer = null; }
    timeouts.forEach(function (id) { window.clearTimeout(id); });
    timeouts = [];
  }

  function makeChip(index, note, flying) {
    var chip = document.createElement("div");
    chip.className = flying ? "chip flying" : "chip";
    chip.appendChild(document.createTextNode("req " + index));
    var meta = document.createElement("span");
    meta.textContent = note;
    chip.appendChild(meta);
    return chip;
  }

  function paint() {
    admittedEl.textContent = admitted + " / " + TOTAL;
    beatsEl.textContent = String(beats);
  }

  function resetQueue() {
    queueEl.textContent = "";
    flightEl.textContent = "";
    admitted = 0;
    beats = 0;
    paint();
  }

  function finish() {
    if (!running) return;
    stopAll();
    running = false;
    runButton.removeAttribute("aria-disabled");
    statusEl.textContent = "Burst finished: " + TOTAL + " of " + TOTAL +
      " requests sent in arrival order, " + beats +
      " keep-alive pings while waiting, no rate-limit errors.";
  }

  function admitOne() {
    var head = queueEl.firstElementChild;
    if (!head) { finish(); return; }

    /* keep the previous admission visible until this one replaces it, so the
       upstream column never looks idle while the counter moves */
    var previous = flightEl.firstElementChild;
    if (previous) previous.remove();

    head.classList.add("flying");
    head.lastElementChild.textContent = "sending";
    queueEl.removeChild(head);
    flightEl.appendChild(head);

    admitted += 1;
    paint();

    later(function () {
      if (head.isConnected) head.lastElementChild.textContent = "200 OK";
    }, 380);

    if (!queueEl.children.length) later(finish, FLIGHT_MS);
  }

  function runBurst() {
    if (running) return;

    stopAll();
    resetQueue();

    if (reduced) {
      /* Not an animation and not invented telemetry: the end state only. */
      admitted = TOTAL;
      beats = 0;
      paint();
      statusEl.textContent = "Reduced motion is on, so this is the final state: six requests sent in arrival order, no keep-alive pings drawn.";
      return;
    }

    running = true;
    runButton.setAttribute("aria-disabled", "true");

    for (var i = 1; i <= TOTAL; i += 1) queueEl.appendChild(makeChip(i, "queued", false));
    statusEl.textContent = "Six requests queued.";
    beats += TOTAL; /* the first heartbeat round reaches every waiting request */
    paint();

    beatTimer = window.setInterval(function () {
      var waiting = queueEl.children.length;
      if (waiting > 0) {
        beats += waiting;
        paint();
      }
    }, BEAT_MS);

    later(admitOne, 320);
    admitTimer = window.setInterval(admitOne, ADMIT_MS);
  }

  function resetSim() {
    stopAll();
    running = false;
    resetQueue();
    runButton.removeAttribute("aria-disabled");
    statusEl.textContent = "Simulator reset.";
  }

  runButton.addEventListener("click", runBurst);
  resetButton.addEventListener("click", resetSim);
  paint();
})();
