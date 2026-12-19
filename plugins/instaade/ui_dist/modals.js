/* Mutations, Create/Manage machine modals, port-forward form, and remote tail actions. */
(function () {
  "use strict";

  const A = window.InstaApp;
  const {
    t,
    state,
    $,
    esc,
    stateLabel,
    rpc,
    toast,
    copyText,
    findMachine,
    diskGiB,
    specText,
    setSelectOptions,
  } = A;

  function renderAll() { if (A.renderAll) A.renderAll(); }
  function renderTopbar() { if (A.renderTopbar) A.renderTopbar(); }
  function renderMachines() { if (A.renderMachines) A.renderMachines(); }
  function renderMonitor() { if (A.renderMonitor) A.renderMonitor(); }
  function renderPorts() { if (A.renderPorts) A.renderPorts(); }
  function renderTopology() { if (A.renderTopology) A.renderTopology(); }
  function renderTail() { if (A.renderTail) A.renderTail(); }
  function refreshOverview(force) { return A.refreshOverview(force); }
  function sampleMonitor(manual) { return A.sampleMonitor(manual); }
  function maybeSample() { return A.maybeSample(); }
  function pollTail() { return A.pollTail(); }

  // ---------------------------------------------------------------------------
  // Mutations & UI actions
  // ---------------------------------------------------------------------------

  async function runMutation(task, options) {
    const opts = options || {};
    if (state.busy) {
      toast(t("toast_busy"), "warn");
      return null;
    }
    state.busy = opts.busy || t("busy_default");
    renderTopbar();
    try {
      const res = await task();
      if (opts.modalClose) opts.modalClose();
      if (opts.success) toast(typeof opts.success === "function" ? opts.success(res) : opts.success, "success");
      await refreshOverview(true);
      if (opts.after) await opts.after(res);
      return res;
    } catch (err) {
      const message = err.message || t("op_failed");
      if (opts.onError) opts.onError(message);
      toast(message, "error");
      await refreshOverview(true);
      return null;
    } finally {
      state.busy = "";
      renderTopbar();
      renderMachines();
      renderPorts();
      renderTopology();
    }
  }

  function actionSelect(machineId) {
    void runMutation(
      () => rpc("select", { machine_id: machineId }, { timeout: 60000 }),
      { busy: t("busy_select"), success: t("ok_select") }
    );
  }

  function actionMachineOp(machineId, action) {
    const labels = {
      start: { busy: t("busy_start"), success: t("ok_start") },
      suspend: { busy: t("busy_suspend"), success: t("ok_suspend") },
      resume: { busy: t("busy_resume"), success: t("ok_resume") },
    };
    const info = labels[action];
    if (!info) return;
    void runMutation(
      () => rpc("action", { machine_id: machineId, action }, { timeout: 220000 }),
      {
        busy: info.busy,
        success: info.success,
        after: () => {
          if (state.monitorMachine === machineId && action === "suspend") {
            state.monitorSample = null;
            state.monitorHistory = [];
            renderMonitor();
          }
          if ((action === "start" || action === "resume") && state.monitorMachine === machineId) {
            state.lastSampleAt = 0;
            void maybeSample();
          }
        },
      }
    );
  }

  function actionUnforward(tunnelId) {
    void runMutation(
      () => rpc("unforward", { forward_id: tunnelId }, { timeout: 30000 }),
      {
        busy: t("busy_unforward"),
        success: t("ok_unforward"),
        after: () => {
          renderPorts();
          renderTopology();
        },
      }
    );
  }

  function handleTopoAction(button) {
    const action = button.getAttribute("data-topo-action");
    const id = button.getAttribute("data-id");
    const tunnelId = button.getAttribute("data-tunnel-id");
    const url = button.getAttribute("data-url");
    if (action === "focus-machine" && id) {
      state.focusMachine = id;
      state.monitorMachine = id;
      state.monitorSample = null;
      state.monitorHistory = [];
      state.monitorError = "";
      renderAll();
      void sampleMonitor(true);
      toast(t("toast_focus_changed"), "info");
      return;
    }
    if (action === "select-machine" && id) {
      actionSelect(id);
      return;
    }
    if (action === "start" || action === "suspend" || action === "resume") {
      if (id) actionMachineOp(id, action);
      return;
    }
    if (action === "manage-machine" && id) {
      const machine = findMachine(id);
      if (machine) openManageModal(machine);
      return;
    }
    if (action === "copy-url" && url) {
      void copyText(url).then((ok) =>
        toast(ok ? t("toast_copied") : t("toast_copy_failed"), ok ? "success" : "error")
      );
      return;
    }
    if (action === "unforward" && tunnelId) {
      actionUnforward(tunnelId);
    }
  }

  function ensureCreateModalRefs(root) {
    return {
      name: root.querySelector("#create-name"),
      template: root.querySelector("#create-template"),
      size: root.querySelector("#create-size"),
      hint: root.querySelector("#create-hint"),
      error: root.querySelector("#create-error"),
      submit: root.querySelector("#create-submit"),
    };
  }

  function fillCreateOptions(refs) {
    const opts = state.options || { templates: [], sizes: [] };
    const templates = [{ value: "", label: t("modal_tpl_default") }].concat(
      (opts.templates || []).map((tpl) => ({ value: tpl.id, label: tpl.label || tpl.id }))
    );
    setSelectOptions(refs.template, templates, refs.template.value || "");
    const sizes = [{ value: "default", label: t("modal_size_default") }].concat(
      (opts.sizes || []).map((s) => ({ value: s.value, label: s.label || s.value }))
    );
    setSelectOptions(refs.size, sizes, refs.size.value || "default");
    let hint = t("modal_hint_billing");
    if (state.optionsLoading) {
      hint = t("modal_hint_loading");
    } else if (state.optionsError) {
      hint = t("modal_hint_sizes_err", { err: state.optionsError });
    } else if (!opts.sizes || !opts.sizes.length) {
      hint = opts.sizes_error || t("modal_hint_sizes_perm");
    } else if (opts.sizes.length === 1) {
      hint = t("modal_hint_one_size");
    }
    if (opts.templates_error) {
      hint += t("modal_hint_tpl_err", { err: opts.templates_error });
    }
    if (refs.hint) refs.hint.textContent = hint;
  }

  function openCreateModal() {
    const root = $("modal-root");
    if (!root) return;
    closeModal();
    const backdrop = document.createElement("div");
    backdrop.className = "modal-backdrop";
    backdrop.innerHTML = `
      <div class="modal" role="dialog" aria-modal="true" aria-label="${esc(t("modal_create_title"))}">
        <div class="modal-head">
          <div>
            <h2>${esc(t("modal_create_title"))}</h2>
            <p>${esc(t("modal_create_sub"))}</p>
          </div>
          <button class="btn btn-ghost btn-icon" type="button" data-modal-close title="${esc(t("modal_close_title"))}">×</button>
        </div>
        <div class="modal-body">
          <div class="form-stack">
            <label class="field">
              <span>${esc(t("modal_machine_name"))}</span>
              <input id="create-name" class="input" type="text" maxlength="120" placeholder="${esc(t("modal_machine_name_ph"))}" autocomplete="off" />
            </label>
            <label class="field">
              <span>${esc(t("modal_template"))}</span>
              <select id="create-template" class="input"></select>
            </label>
            <label class="field">
              <span>${esc(t("modal_size"))}</span>
              <select id="create-size" class="input"></select>
            </label>
            <p id="create-hint" class="form-hint">${esc(t("modal_hint_loading"))}</p>
            <p id="create-error" class="form-error hidden"></p>
          </div>
        </div>
        <div class="modal-foot">
          <button class="btn btn-secondary" type="button" data-modal-close>${esc(t("modal_cancel"))}</button>
          <button class="btn btn-primary" id="create-submit" type="button">${esc(t("modal_create_submit"))}</button>
        </div>
      </div>`;
    root.appendChild(backdrop);
    state.modal = "create";
    state.modalClose = closeModal;
    const refs = ensureCreateModalRefs(backdrop);
    refs.template.innerHTML = `<option value="">${esc(t("modal_loading"))}</option>`;
    refs.size.innerHTML = `<option value="default">${esc(t("modal_loading"))}</option>`;
    refs.submit.disabled = true;
    backdrop.addEventListener("click", (event) => {
      if (event.target === backdrop) closeModal();
      const closer = event.target.closest && event.target.closest("[data-modal-close]");
      if (closer) closeModal();
    });
    refs.submit.addEventListener("click", () => {
      const name = refs.name.value.trim();
      if (!name) {
        showCreateError(refs, t("err_need_name"));
        refs.name.focus();
        return;
      }
      if (state.busy) return;
      const template = refs.template.value || "";
      const size = refs.size.value || "default";
      refs.submit.disabled = true;
      refs.submit.innerHTML = `<span class="spinner"></span> ${esc(t("modal_creating"))}`;
      showCreateError(refs, "");
      const close = closeModal;
      const modalName = refs.name;
      void runMutation(
        () =>
          rpc(
            "create",
            { name, template, size },
            { timeout: 220000 }
          ),
        {
          busy: t("busy_create"),
          success: (res) => (res && res.message) || t("ok_create"),
          modalClose: close,
          onError: (message) => {
            if (state.modal === "create") {
              showCreateError(refs, message);
              refs.submit.disabled = false;
              refs.submit.textContent = t("modal_create_submit");
            }
          },
        }
      ).finally(() => {
        if (state.modal === "create" && modalName && modalName.isConnected) {
          refs.submit.disabled = Boolean(state.busy);
          refs.submit.textContent = t("modal_create_submit");
        }
      });
    });
    refs.name.focus();
    fillCreateOptions(refs);
    void loadOptions(true).then(() => {
      if (state.modal !== "create") return;
      const fresh = ensureCreateModalRefs(root);
      if (fresh.name && fresh.name.isConnected) {
        fillCreateOptions(fresh);
        fresh.submit.disabled = Boolean(state.busy);
      }
    });
  }

  function showCreateError(refs, message) {
    if (!refs.error) return;
    refs.error.textContent = message || "";
    refs.error.classList.toggle("hidden", !message);
  }

  async function loadOptions(force) {
    if (state.optionsPromise) return state.optionsPromise;
    if (state.options && !force) return state.options;
    state.optionsLoading = true;
    state.optionsPromise = (async function () {
      try {
        const res = await rpc("options", {}, { timeout: 25000 });
        state.options = res;
        state.optionsError = "";
      } catch (err) {
        state.optionsError = err.message || t("read_failed");
        state.options = {
          templates: [],
          sizes: [],
          templates_error: state.optionsError,
          sizes_error: state.optionsError,
        };
      }
      return state.options;
    })();
    try {
      return await state.optionsPromise;
    } finally {
      state.optionsLoading = false;
      state.optionsPromise = null;
    }
  }

  function openManageModal(machine) {
    const root = $("modal-root");
    if (!root) return;
    closeModal();
    const isStopped = machine.state === "stopped";
    const curSpec = (machine && machine.spec) || {};
    const curCpu = curSpec.vcpus != null ? curSpec.vcpus : machine.vcpus;
    const curMem = curSpec.memMiB != null ? curSpec.memMiB : machine.memMiB;
    const curSizeKey = curCpu && curMem ? `${curCpu}:${curMem}` : "";
    const curDisk = diskGiB(machine);
    const backdrop = document.createElement("div");
    backdrop.className = "modal-backdrop";
    backdrop.innerHTML = `
      <div class="modal" role="dialog" aria-modal="true" aria-label="${esc(t("modal_manage_title"))}">
        <div class="modal-head">
          <div>
            <h2>${esc(machine.name)}</h2>
            <p>${esc(machine.id)} · ${esc(stateLabel(machine.state))} · ${esc(specText(machine))}</p>
          </div>
          <button class="btn btn-ghost btn-icon" type="button" data-modal-close title="${esc(t("modal_close_title"))}">×</button>
        </div>
        <div class="modal-body">
          <div class="form-stack">
            <label class="field">
              <span>${esc(t("modal_rename"))}</span>
              <div class="inline-controls">
                <input id="manage-name" class="input" type="text" maxlength="120" value="${esc(machine.name)}" />
                <button class="btn btn-secondary" id="manage-rename" type="button">${esc(t("modal_save_name"))}</button>
              </div>
            </label>
          </div>
          <div class="form-stack" style="margin-top:14px;padding-top:14px;border-top:1px solid var(--hairline)">
            <h3 style="margin:0;font-size:13px">${esc(t("modal_resize_title"))}</h3>
            <label class="field">
              <span>${esc(t("modal_resize_spec"))}</span>
              <select id="manage-size" class="input" ${isStopped ? "" : "disabled"}></select>
            </label>
            ${isStopped ? "" : `<p class="form-hint" style="margin:0">${esc(t("modal_resize_spec_stopped_hint"))}</p>`}
            <label class="field">
              <span>${esc(t("modal_resize_disk"))}</span>
              <div class="inline-controls">
                <input id="manage-disk" class="input" type="number" min="1" max="1024" step="1" placeholder="${esc(t("modal_resize_disk_ph"))}" value="${curDisk != null ? esc(curDisk) : ""}" />
                <button class="btn btn-primary" id="manage-resize" type="button">${esc(t("modal_resize_apply"))}</button>
              </div>
            </label>
            <p id="manage-resize-hint" class="form-hint" style="margin:0">${esc(
              isStopped
                ? t("modal_resize_disk_hint_stopped", { limit: "" })
                : t("modal_resize_disk_hint_running", { limit: "" })
            )}</p>
          </div>
          <div class="danger-zone">
            <h3>${esc(t("modal_danger_title"))}</h3>
            <p class="form-hint">${esc(t("modal_danger_sub"))}</p>
            <input id="manage-confirm" class="input" type="text" placeholder="${esc(t("modal_confirm_ph", { id: machine.id }))}" autocomplete="off" />
            <div class="inline-controls">
              <button class="btn btn-secondary" id="manage-stop" type="button">${esc(t("modal_stop_btn"))}</button>
              <button class="btn btn-danger" id="manage-delete" type="button">${esc(t("modal_delete_btn"))}</button>
            </div>
            <p id="manage-error" class="form-error hidden"></p>
          </div>
        </div>
        <div class="modal-foot">
          <button class="btn btn-secondary" type="button" data-modal-close>${esc(t("btn_close"))}</button>
        </div>
      </div>`;
    root.appendChild(backdrop);
    state.modal = "manage";
    state.modalClose = closeModal;
    const nameInput = backdrop.querySelector("#manage-name");
    const sizeSelect = backdrop.querySelector("#manage-size");
    const diskInput = backdrop.querySelector("#manage-disk");
    const resizeHint = backdrop.querySelector("#manage-resize-hint");
    const resizeBtn = backdrop.querySelector("#manage-resize");
    const confirmInput = backdrop.querySelector("#manage-confirm");
    const renameBtn = backdrop.querySelector("#manage-rename");
    const stopBtn = backdrop.querySelector("#manage-stop");
    const deleteBtn = backdrop.querySelector("#manage-delete");
    const errorEl = backdrop.querySelector("#manage-error");
    let maxDiskGiB = 1024;
    const showError = (message) => {
      errorEl.textContent = message || "";
      errorEl.classList.toggle("hidden", !message);
    };
    const fillResizeOptions = () => {
      const opts = state.options || { sizes: [], max_disk_gib: null };
      const keepLabel = t("modal_resize_spec_keep", { spec: specText(machine) });
      const items = [{ value: "", label: keepLabel }].concat(
        (opts.sizes || []).map((s) => ({ value: s.value, label: s.label || s.value }))
      );
      const selectedVal =
        isStopped && curSizeKey && items.some((it) => it.value === curSizeKey) ? curSizeKey : "";
      setSelectOptions(sizeSelect, items, selectedVal);
      if (opts.max_disk_gib && Number(opts.max_disk_gib) > 0) {
        maxDiskGiB = Number(opts.max_disk_gib);
        diskInput.max = String(maxDiskGiB);
        const limitText = t("modal_resize_disk_limit", { max: maxDiskGiB });
        resizeHint.textContent = isStopped
          ? t("modal_resize_disk_hint_stopped", { limit: limitText })
          : t("modal_resize_disk_hint_running", { limit: limitText });
      }
    };
    fillResizeOptions();
    void loadOptions(false).then(() => {
      if (state.modal === "manage" && sizeSelect.isConnected) fillResizeOptions();
    });
    const close = closeModal;
    backdrop.addEventListener("click", (event) => {
      if (event.target === backdrop) closeModal();
      const closer = event.target.closest && event.target.closest("[data-modal-close]");
      if (closer) closeModal();
    });
    resizeBtn.addEventListener("click", () => {
      if (state.busy) return;
      const chosenSize = isStopped ? (sizeSelect.value || "").trim() : "";
      const sizeChanged = Boolean(chosenSize && chosenSize !== curSizeKey);
      const rawDisk = diskInput.value.trim();
      let diskChanged = false;
      let nextDisk = null;
      if (rawDisk !== "") {
        const parsed = Number(rawDisk);
        if (!Number.isInteger(parsed) || parsed < 1 || parsed > maxDiskGiB) {
          showError(t("err_resize_disk_range", { max: maxDiskGiB }));
          diskInput.focus();
          return;
        }
        if (curDisk == null || parsed !== curDisk) {
          diskChanged = true;
          nextDisk = parsed;
        }
      }
      if (!sizeChanged && !diskChanged) {
        showError(t("err_resize_no_change"));
        return;
      }
      showError("");
      resizeBtn.disabled = true;
      resizeBtn.innerHTML = `<span class="spinner"></span> ${esc(t("modal_resize_applying"))}`;
      const payload = { machine_id: machine.id };
      if (sizeChanged) payload.size = chosenSize;
      if (diskChanged) payload.disk_gib = nextDisk;
      void runMutation(
        () => rpc("resize", payload, { timeout: 220000 }),
        {
          busy: t("busy_resize"),
          success: (res) => (res && res.message) || t("ok_resize"),
          modalClose: close,
          onError: (message) => {
            if (state.modal === "manage") showError(message);
          },
        }
      ).finally(() => {
        if (state.modal === "manage" && resizeBtn.isConnected) {
          resizeBtn.disabled = Boolean(state.busy);
          resizeBtn.textContent = t("modal_resize_apply");
        }
      });
    });
    renameBtn.addEventListener("click", () => {
      const name = nameInput.value.trim();
      if (!name) {
        showError(t("err_need_new_name"));
        return;
      }
      if (state.busy) return;
      showError("");
      void runMutation(
        () => rpc("rename", { machine_id: machine.id, name }, { timeout: 60000 }),
        {
          busy: t("busy_rename"),
          success: (res) => (res && res.message) || t("ok_rename"),
          modalClose: close,
          onError: (message) => {
            if (state.modal === "manage") showError(message);
          },
        }
      );
    });
    stopBtn.addEventListener("click", () => {
      if (confirmInput.value.trim() !== machine.id) {
        showError(t("err_confirm_mismatch"));
        return;
      }
      if (state.busy) return;
      showError("");
      void runMutation(
        () =>
          rpc(
            "action",
            { machine_id: machine.id, action: "stop", confirm: machine.id },
            { timeout: 220000 }
          ),
        {
          busy: t("busy_stop"),
          success: (res) => (res && res.message) || t("ok_stop"),
          modalClose: close,
          onError: (message) => {
            if (state.modal === "manage") showError(message);
          },
        }
      );
    });
    deleteBtn.addEventListener("click", () => {
      if (confirmInput.value.trim() !== machine.id) {
        showError(t("err_confirm_mismatch"));
        return;
      }
      if (state.busy) return;
      showError("");
      void runMutation(
        () =>
          rpc(
            "delete",
            { machine_id: machine.id, confirm: machine.id },
            { timeout: 220000 }
          ),
        {
          busy: t("busy_delete"),
          success: (res) => (res && res.message) || t("ok_delete"),
          modalClose: close,
          onError: (message) => {
            if (state.modal === "manage") showError(message);
          },
        }
      );
    });
    nameInput.focus();
  }

  function closeModal() {
    const root = $("modal-root");
    if (root) root.innerHTML = "";
    if (state.modal && state.busy && state.modalClose) {
      /* keep runMutation callbacks aware via modal close fn */
    }
    state.modal = null;
    state.modalClose = null;
  }

  async function submitForward(event) {
    if (event) event.preventDefault();
    if (state.busy) return;
    const machineId = $("port-machine") ? $("port-machine").value : "";
    const remote = $("port-remote") ? $("port-remote").value.trim() : "";
    const local = $("port-local") ? $("port-local").value.trim() : "";
    const protocol = $("port-protocol") ? $("port-protocol").value : "http";
    const label = $("port-label") ? $("port-label").value.trim() : "";
    if (!machineId) {
      toast(t("toast_pick_machine"), "warn");
      return;
    }
    if (!remote) {
      toast(t("toast_need_remote_port"), "warn");
      return;
    }
    const btn = $("btn-port-forward");
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = `<span class="spinner"></span> ${esc(t("btn_port_forwarding"))}`;
    }
    try {
      await runMutation(
        () =>
          rpc(
            "forward",
            {
              machine_id: machineId,
              remote_port: Number(remote),
              local_port: local ? Number(local) : null,
              protocol,
              label,
            },
            { timeout: 45000 }
          ),
        {
          busy: t("busy_forward"),
          success: (res) => {
            const forward = res && res.forward;
            return forward && forward.local_url
              ? t("ok_forward_url", { url: forward.local_url })
              : t("ok_forward");
          },
        }
      );
      const remoteEl = $("port-remote");
      if (remoteEl) remoteEl.value = "";
      const localEl = $("port-local");
      if (localEl) localEl.value = "";
      const labelEl = $("port-label");
      if (labelEl) labelEl.value = "";
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = t("btn_port_forward");
      }
    }
  }

  function toggleTail() {
    const tail = state.tail;
    if (tail.active) {
      tail.active = false;
      tail.status = t("tail_stopped");
      tail.error = "";
      renderTail();
      return;
    }
    const machineId = $("tail-machine") ? $("tail-machine").value : "";
    const path = $("tail-path") ? $("tail-path").value.trim() : "";
    if (!machineId) {
      toast(t("toast_pick_tail_machine"), "warn");
      return;
    }
    if (!path) {
      toast(t("toast_need_tail_path"), "warn");
      const input = $("tail-path");
      if (input) input.focus();
      return;
    }
    tail.active = true;
    tail.machineId = machineId;
    tail.path = path;
    tail.content = "";
    tail.error = "";
    tail.status = t("tail_loading");
    renderTail();
    void pollTail();
  }


  Object.assign(A, {
    runMutation,
    actionSelect,
    actionMachineOp,
    actionUnforward,
    handleTopoAction,
    openCreateModal,
    loadOptions,
    openManageModal,
    closeModal,
    submitForward,
    toggleTail,
  });
})();
