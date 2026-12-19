// A tiny stand-in for the bits of chrome.* that Pigeon's content script touches, so the unmodified
// extension script runs inside a Camoufox page. Python talks to it through window.__pigeon.send().
(function (settings) {
  var listeners = [];
  // Real input: the content script queues pointer paths, wheel ticks, clicks and key presses here; the Python bridge takes them on its
  // next poll, performs them with the browser's own mouse and keyboard (trusted events), and reports back through done().
  var queue = [], waiting = {}, seq = 0;
  var api = {
    native: true,
    input: function (op) {
      return new Promise(function (resolve) { seq += 1; waiting[seq] = resolve; queue.push({ id: seq, op: op }); });
    },
    drain: function () { return queue.splice(0, queue.length); },
    done: function (results) {
      for (var i = 0; i < results.length; i++) {
        var w = waiting[results[i].id];
        if (w) { delete waiting[results[i].id]; w({ ok: !!results[i].ok, error: results[i].error || null }); }
      }
    },
    stopped: false,
    send: function (msg) {
      return new Promise(function (resolve) {
        for (var i = 0; i < listeners.length; i++) {
          if (listeners[i](msg, {}, resolve) === true) return; // handler will call resolve later
        }
        resolve(undefined);
      });
    },
  };
  Object.defineProperty(window, '__pigeon', { value: api, enumerable: false, configurable: true });
  window.chrome = {
    runtime: {
      onMessage: { addListener: function (f) { listeners.push(f); } },
      sendMessage: function (m) {
        if (m && m.type === 'user-stop') api.stopped = true; // the on-page Stop button
        return Promise.resolve({ ok: true });
      },
    },
    storage: {
      local: { get: function () { return Promise.resolve({ settings: settings }); } },
      onChanged: { addListener: function () {} },
    },
  };
})
