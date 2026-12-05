/* llm-pacer landing page behaviour: copy buttons, reveals, queue simulator. */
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

  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  var sim = document.getElementById("sim");
  if (!sim) return;

  var queueEl = document.getElementById("sim-queue");
  var flightEl = document.getElementById("sim-flight");
  var admittedEl = document.getElementById("sim-admitted");
  var beatsEl = document.getElementById("sim-beats");
  var errorsEl = document.getElementById("sim-429");
  var statusEl = document.getElementById("sim-status");
  var runButton = document.getElementById("sim-run");
  var resetButton = document.getElementById("sim-reset");

  var TOTAL = 6;
  var ADMIT_MS = 850;
  var FLIGHT_MS = 520;
  var BEAT_MS = 900;

  var admitted = 0;
  var beats = 0;
  var admitTimer = null;
  var beatTimer = null;
  var running = false;

  queueEl.setAttribute("data-empty", "idle — nothing queued");
  flightEl.setAttribute("data-empty", "waiting for traffic");

  function makeChip(index) {
    var chip = document.createElement("div");
    chip.className = "chip";
    chip.appendChild(document.createTextNode("req " + index));
    var meta = document.createElement("span");
    meta.textContent = "queued";
    chip.appendChild(meta);
    return chip;
  }

  function stopTimers() {
    if (admitTimer) { window.clearInterval(admitTimer); admitTimer = null; }
    if (beatTimer) { window.clearInterval(beatTimer); beatTimer = null; }
  }

  function paint() {
    admittedEl.textContent = admitted + " / " + TOTAL;
    beatsEl.textContent = String(beats);
    errorsEl.textContent = "0";
  }

  function finish() {
    if (!running) return;
    stopTimers();
    running = false;
    runButton.disabled = false;
    statusEl.textContent = "Burst finished: " + TOTAL + " of " + TOTAL + " admitted in arrival order, " + beats + " heartbeats sent, no upstream 429s.";
  }

  function admitOne() {
    var head = queueEl.firstElementChild;
    if (!head) { finish(); return; }

    /* the previous admission stays visible until this one replaces it, so the
       upstream column never looks idle while the counter moves */
    var previous = flightEl.firstElementChild;
    if (previous) previous.remove();

    head.classList.add("flying");
    head.lastElementChild.textContent = "in flight";
    queueEl.removeChild(head);
    flightEl.appendChild(head);

    admitted += 1;
    paint();

    window.setTimeout(function () {
      if (head.isConnected) head.lastElementChild.textContent = "200 OK";
    }, 380);

    if (!queueEl.children.length) {
      window.setTimeout(finish, FLIGHT_MS);
    }
  }

  function runBurst() {
    if (running) return;

    stopTimers();
    queueEl.textContent = "";
    flightEl.textContent = "";
    admitted = 0;
    beats = 0;
    paint();

    if (reduced) {
      admitted = TOTAL;
      beats = 4;
      paint();
      statusEl.textContent = "All six requests admitted in arrival order.";
      return;
    }

    running = true;
    runButton.disabled = true;

    for (var i = 1; i <= TOTAL; i += 1) {
      queueEl.appendChild(makeChip(i));
    }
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

    window.setTimeout(function () { admitOne(); }, 320);
    admitTimer = window.setInterval(admitOne, ADMIT_MS);
    sim.dataset.running = "true";
  }

  function resetSim() {
    stopTimers();
    running = false;
    sim.dataset.running = "false";
    queueEl.textContent = "";
    flightEl.textContent = "";
    admitted = 0;
    beats = 0;
    paint();
    runButton.disabled = false;
    statusEl.textContent = "Simulator reset.";
  }

  runButton.addEventListener("click", runBurst);
  resetButton.addEventListener("click", resetSim);
  paint();
})();
