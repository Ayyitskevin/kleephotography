/* Chunked gallery upload. Three files at a time, 8 MB chunks, one retry path
   for a lost response: the server treats an exact replay as success. */
(function (root) {
  var CHUNK_BYTES = 8 * 1024 * 1024;
  var CONCURRENCY = 3;
  var ATTEMPTS = 3;

  function chunkPlan(size, chunkBytes) {
    var step = chunkBytes || CHUNK_BYTES;
    var plan = [];
    var offset = 0;
    if (size <= 0) return [{ offset: 0, length: 0 }];
    while (offset < size) {
      var length = Math.min(step, size - offset);
      plan.push({ offset: offset, length: length });
      offset += length;
    }
    return plan;
  }

  function wait(ms) {
    if (!ms) return Promise.resolve();
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  function sendChunk(fetchImpl, url, chunk, attempt, retryDelay) {
    return fetchImpl(url, { method: "PUT", body: chunk }).then(
      function (res) {
        if (res.status >= 500 && attempt + 1 < ATTEMPTS) {
          return wait(retryDelay).then(function () {
            return sendChunk(fetchImpl, url, chunk, attempt + 1, retryDelay);
          });
        }
        return res;
      },
      function (err) {
        if (attempt + 1 < ATTEMPTS) {
          return wait(retryDelay).then(function () {
            return sendChunk(fetchImpl, url, chunk, attempt + 1, retryDelay);
          });
        }
        throw err;
      }
    );
  }

  function uploadFile(file, opts) {
    var fetchImpl = opts.fetchImpl;
    var retryDelay = opts.retryDelay == null ? 200 : opts.retryDelay;
    var base = "/admin/galleries/" + opts.galleryId + "/uploads";
    return fetchImpl(base + "/init", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        filename: file.name,
        size: file.size,
        section_id: opts.sectionId == null ? null : opts.sectionId,
      }),
    }).then(function (initRes) {
      if (!initRes.ok) {
        var err = new Error("init failed");
        err.status = initRes.status;
        throw err;
      }
      return initRes.json().then(function (init) {
        var plan = chunkPlan(file.size, init.chunk_bytes || CHUNK_BYTES);
        var sent = 0;
        var chain = Promise.resolve();
        plan.forEach(function (part) {
          chain = chain.then(function () {
            var blob = file.slice(part.offset, part.offset + part.length);
            var url = base + "/" + init.upload_id + "?offset=" + part.offset;
            return sendChunk(fetchImpl, url, blob, 0, retryDelay).then(function (res) {
              if (!res.ok) {
                var bad = new Error("chunk failed");
                bad.status = res.status;
                throw bad;
              }
              sent += part.length;
              if (opts.onProgress) opts.onProgress(sent, file.size);
            });
          });
        });
        return chain.then(function () {
          return fetchImpl(base + "/" + init.upload_id + "/complete", { method: "POST" });
        }).then(function (done) {
          if (!done.ok) {
            var fail = new Error("complete failed");
            fail.status = done.status;
            throw fail;
          }
          return done.json();
        });
      });
    });
  }

  function uploadAll(files, opts) {
    var queue = Array.prototype.slice.call(files);
    var results = [];
    var active = 0;
    return new Promise(function (resolve) {
      function finishOne() {
        active -= 1;
        if (!queue.length && active === 0) resolve(results);
        else pump();
      }
      function pump() {
        while (active < CONCURRENCY && queue.length) {
          active += 1;
          (function (file) {
            var fileOpts = Object.assign({}, opts, {
              onProgress: function (sent, total) {
                if (opts.onFileProgress) opts.onFileProgress(file, sent, total);
              },
            });
            uploadFile(file, fileOpts).then(
              function (body) { results.push({ file: file, body: body }); },
              function (err) { results.push({ file: file, error: err }); }
            ).then(finishOne);
          })(queue.shift());
        }
        if (!queue.length && active === 0) resolve(results);
      }
      pump();
    });
  }

  function bind(form) {
    if (!form || typeof document === "undefined") return;
    var galleryId = form.getAttribute("data-gallery");
    var input = form.querySelector('input[type=file]');
    var drop = form.querySelector("[data-drop]");
    var list = form.querySelector("[data-queue]");
    var msg = document.getElementById("upmsg");

    function sectionId() {
      var sel = form.querySelector('select[name=section_id]');
      if (!sel || sel.value === "") return null;
      return Number(sel.value);
    }

    function row(file) {
      var li = document.createElement("li");
      li.className = "sr-up-file";
      var name = document.createElement("span");
      name.textContent = file.name;
      var bar = document.createElement("progress");
      bar.max = 100;
      bar.value = 0;
      li.appendChild(name);
      li.appendChild(bar);
      list.hidden = false;
      list.appendChild(li);
      return bar;
    }

    function run(fileList) {
      var files = Array.prototype.slice.call(fileList || []);
      if (!files.length) return;
      msg.textContent = "";
      var bars = new Map();
      files.forEach(function (file) { bars.set(file, row(file)); });
      uploadAll(files, {
        galleryId: galleryId,
        sectionId: sectionId(),
        fetchImpl: function (url, options) { return fetch(url, options); },
        onFileProgress: function (file, sent, total) {
          var bar = bars.get(file);
          if (bar && total) bar.value = Math.round(100 * sent / total);
        },
      }).then(function (results) {
        var accepted = 0;
        var failed = 0;
        results.forEach(function (item) {
          if (item.body && item.body.accepted) accepted += item.body.accepted;
          else failed += 1;
        });
        if (accepted && !failed) {
          msg.textContent = "Uploaded " + accepted + " · processing…";
          setTimeout(function () { location.reload(); }, 1500);
        } else if (accepted) {
          msg.textContent = "Uploaded " + accepted + " · " + failed + " failed";
        } else {
          msg.textContent = "Upload failed";
        }
      });
    }

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      run(input.files);
    });
    if (drop) {
      drop.addEventListener("dragover", function (event) {
        event.preventDefault();
        drop.classList.add("is-over");
      });
      drop.addEventListener("dragleave", function () { drop.classList.remove("is-over"); });
      drop.addEventListener("drop", function (event) {
        event.preventDefault();
        drop.classList.remove("is-over");
        if (event.dataTransfer) run(event.dataTransfer.files);
      });
      drop.addEventListener("click", function () { input.click(); });
    }
  }

  root.miseUploader = {
    CHUNK_BYTES: CHUNK_BYTES,
    CONCURRENCY: CONCURRENCY,
    chunkPlan: chunkPlan,
    uploadFile: uploadFile,
    uploadAll: uploadAll,
    bind: bind,
  };

  if (typeof document !== "undefined") bind(document.getElementById("upform"));
})(typeof globalThis !== "undefined" ? globalThis : this);
