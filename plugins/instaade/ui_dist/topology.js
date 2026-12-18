/* Interactive SVG topology layout, rendering, detail pane, and pan/zoom. */
(function () {
  "use strict";

  const A = window.InstaApp;
  const {
    t,
    state,
    $,
    SVG_NS,
    esc,
    truncate,
    fmtDateTime,
    stateTone,
    stateLabel,
    machines,
    tunnels,
    sessions,
    syncData,
    tunnelUrl,
    specText,
  } = A;

  // ---------------------------------------------------------------------------
  // Topology graph
  // ---------------------------------------------------------------------------

  function svgEl(tag, attrs, text) {
    const el = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach((key) => {
        if (attrs[key] !== undefined && attrs[key] !== null) {
          el.setAttribute(key, String(attrs[key]));
        }
      });
    }
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function buildTopologyData() {
    const ov = state.overview || {};
    const list = machines();
    const tlist = tunnels();
    const slist = sessions();
    const sync = syncData();
    const activeTransfers = Array.isArray(sync.active) ? sync.active : [];
    const activeByMachine = {};
    activeTransfers.forEach((tr) => {
      activeByMachine[tr.machine_id] = (activeByMachine[tr.machine_id] || 0) + 1;
    });
    const nodes = [];
    const edges = [];
    const childrenByMachine = {};
    list.forEach((m) => {
      childrenByMachine[m.id] = [];
    });
    slist.forEach((s) => {
      if (!childrenByMachine[s.machine_id]) childrenByMachine[s.machine_id] = [];
      childrenByMachine[s.machine_id].push({
        id: `session:${s.session_id}`,
        kind: "session",
        title: t("topo_session_title", { id: truncate(s.thread_id || s.session_id, 14) }),
        sub: `root ${truncate(s.root || "", 16)}`,
        meta: [
          [t("topo_meta_session_id"), s.session_id || "—"],
          [t("topo_meta_thread"), s.thread_id || "—"],
          [t("topo_meta_remote_root"), s.root || "—"],
          [t("topo_meta_workspace"), s.workspace || "—"],
          [t("topo_meta_state"), stateLabel(s.state || "ready")],
        ],
        actions: [],
      });
    });
    tlist.forEach((tun) => {
      const mid = tun.machine_id || "";
      if (!childrenByMachine[mid]) childrenByMachine[mid] = [];
      const url = tunnelUrl(tun);
      childrenByMachine[mid].push({
        id: `tunnel:${tun.forward_id}`,
        kind: "tunnel",
        machineId: mid,
        title: `${tun.protocol || "http"} :${tun.remote_port} → :${tun.local_port}`,
        sub: tun.label || (tun.owner === "panel" ? t("topo_panel_tunnel") : t("topo_session_tunnel")),
        meta: [
          [t("topo_meta_machine"), mid],
          [t("topo_meta_remote_port"), String(tun.remote_port)],
          [t("topo_meta_local_addr"), `${tun.local_host || "127.0.0.1"}:${tun.local_port}`],
          [t("topo_meta_protocol"), tun.protocol || "http"],
          ["URL", url],
          [
            t("topo_meta_source"),
            tun.owner === "panel" ? t("owner_panel") : tun.owner || t("owner_session"),
          ],
        ],
        actions: [
          { action: "copy-url", label: t("btn_copy_url"), url },
          {
            action: "unforward",
            label: t("btn_close_tunnel"),
            tunnelId: tun.forward_id,
            danger: true,
          },
        ],
      });
    });

    const childLimit = 5;
    const bands = list.map((m) => {
      const all = childrenByMachine[m.id] || [];
      const shown = all.slice(0, childLimit);
      const extra = all.slice(childLimit);
      const childrenHeight = (shown.length + (extra.length ? 1 : 0)) * 26;
      const band = Math.max(64, childrenHeight + 10);
      return { machine: m, children: shown, extra, band };
    });
    const totalBands =
      bands.reduce((sum, b) => sum + b.band, 0) +
      Math.max(0, bands.length - 1) * 12;
    const height = Math.max(380, totalBands + 100);
    const midY = height / 2;
    nodes.push({
      id: "local",
      kind: "local",
      title: t("topo_local_title"),
      sub: t("topo_local_sub"),
      x: 86,
      y: midY,
      w: 150,
      h: 58,
      meta: [
        [t("topo_meta_role"), t("topo_meta_role_val")],
        [t("topo_meta_remote_root"), (ov.settings && ov.settings.remote_root) || "—"],
        [t("topo_meta_local_tunnels"), t("ports_count", { n: tlist.length })],
        [t("topo_meta_active_transfers"), String(activeTransfers.length)],
      ],
      actions: [],
    });
    nodes.push({
      id: "plugin",
      kind: "service",
      title: t("topo_plugin_title"),
      sub: "ext.tobi-official.instaade",
      x: 268,
      y: midY,
      w: 150,
      h: 58,
      meta: [
        [t("topo_meta_plugin_id"), ov.plugin_id || "tobi-official/instaade"],
        [t("topo_meta_version"), ov.version || "—"],
        [t("topo_meta_active_sessions"), String(slist.length)],
        [t("topo_meta_file_sync"), t("topo_sync_in_progress", { n: activeTransfers.length })],
      ],
      actions: [],
    });
    nodes.push({
      id: "api",
      kind: "service",
      title: "InstaBox API",
      sub: "api.instabox.sh",
      x: 450,
      y: midY,
      w: 150,
      h: 58,
      meta: [
        [t("topo_meta_endpoint"), "https://api.instabox.sh/v1"],
        [t("topo_meta_machines_count"), String(list.length)],
        [t("topo_meta_transport"), t("topo_meta_transport_val")],
        [t("topo_meta_auth"), ov.has_key ? t("topo_auth_ok") : t("topo_auth_missing")],
      ],
      actions: [],
    });
    const nodeMap = {};
    nodes.forEach((n) => {
      nodeMap[n.id] = n;
    });
    edges.push({ from: "local", to: "plugin", kind: "normal" });
    edges.push({ from: "plugin", to: "api", kind: "normal" });

    let cursor = 46;
    bands.forEach((band) => {
      const m = band.machine;
      const machineId = `machine:${m.id}`;
      const my = cursor + band.band / 2;
      const machineSessions = slist.filter((s) => s.machine_id === m.id).length;
      const machineTunnels = tlist.filter((tun) => tun.machine_id === m.id).length;
      const activeCount = activeByMachine[m.id] || 0;
      const selected = ov.selected === m.id;
      const actions = [
        { action: "focus-machine", label: t("btn_focus_machine"), machineId: m.id },
      ];
      if (m.state === "running") {
        if (!selected) {
          actions.push({
            action: "select-machine",
            label: t("btn_select"),
            machineId: m.id,
            primary: true,
          });
        }
        actions.push({ action: "suspend", label: t("btn_suspend"), machineId: m.id });
      } else if (m.state === "suspended") {
        actions.push({
          action: "resume",
          label: t("btn_resume"),
          machineId: m.id,
          primary: true,
        });
      } else if (m.state === "stopped") {
        actions.push({
          action: "start",
          label: t("btn_start"),
          machineId: m.id,
          primary: true,
        });
      }
      actions.push({ action: "manage-machine", label: t("btn_manage"), machineId: m.id });
      const machineNode = {
        id: machineId,
        kind: "machine",
        machineId: m.id,
        state: m.state,
        title: m.name,
        sub: `${m.id} · ${specText(m)}`,
        sub2: t("topo_machine_sub2", {
          s: machineSessions,
          t: machineTunnels,
          active: activeCount ? t("topo_machine_active", { n: activeCount }) : "",
          sel: selected ? t("topo_machine_selected") : "",
        }),
        x: 646,
        y: my,
        w: 178,
        h: 64,
        meta: [
          [t("topo_meta_machine_id"), m.id],
          [
            t("topo_meta_state"),
            `${stateLabel(m.state)}${
              m.desiredState ? t("topo_desired_suffix", { state: stateLabel(m.desiredState) }) : ""
            }`,
          ],
          [t("topo_meta_spec"), specText(m)],
          [t("topo_meta_selected"), selected ? t("topo_selected_yes") : t("topo_selected_no")],
          [t("topo_meta_region"), m.region || m.hostname || "—"],
          [t("topo_meta_created"), m.createdAt ? fmtDateTime(m.createdAt) : "—"],
        ],
        actions,
      };
      nodes.push(machineNode);
      nodeMap[machineNode.id] = machineNode;
      edges.push({ from: "api", to: machineNode.id, kind: "normal" });
      edges.push({
        from: "plugin",
        to: machineNode.id,
        kind: activeCount > 0 ? "flow" : "normal",
      });
      const childSlots = band.children.slice();
      if (band.extra.length) {
        childSlots.push({
          id: `more:${m.id}`,
          kind: "more",
          title: t("topo_more_title", { n: band.extra.length }),
          sub: t("topo_more_sub"),
          meta: band.extra.map((item) => [
            item.kind === "tunnel" ? t("topo_kind_tunnel") : t("topo_kind_session"),
            item.title,
          ]),
          actions: [],
        });
      }
      const childHeight = childSlots.length * 26;
      const start = cursor + (band.band - childHeight) / 2 + 13;
      childSlots.forEach((child, idx) => {
        const cy = start + idx * 26;
        if (child.kind === "more") {
          const moreNode = {
            id: child.id,
            kind: "more",
            title: child.title,
            sub: child.sub,
            x: 864,
            y: cy,
            w: 156,
            h: 22,
            meta: [[t("topo_more_note_lbl"), t("topo_more_note_val")], ...child.meta],
            actions: [],
          };
          nodes.push(moreNode);
          nodeMap[moreNode.id] = moreNode;
          edges.push({ from: machineId, to: moreNode.id, kind: "normal" });
          return;
        }
        const node = {
          ...child,
          x: 864,
          y: cy,
          w: 156,
          h: 22,
        };
        nodes.push(node);
        nodeMap[node.id] = node;
        edges.push({
          from: machineId,
          to: node.id,
          kind: child.kind === "tunnel" ? "flow-tunnel-edge" : "normal",
        });
        if (child.kind === "tunnel") {
          edges.push({ from: node.id, to: "local", kind: "flow-tunnel" });
        }
      });
      cursor += band.band + 12;
    });

    const selected = state.topo.selected;
    const signature = JSON.stringify({
      height,
      selected,
      nodes: nodes.map((n) => [
        n.id,
        n.kind,
        n.title,
        n.sub,
        n.sub2 || "",
        n.state || "",
        n.x,
        n.y,
      ]),
      edges: edges.map((e) => [e.from, e.to, e.kind]),
    });
    return { nodes, nodeMap, edges, height, signature };
  }

  function edgePath(from, to) {
    const x1 = from.x + from.w / 2;
    const y1 = from.y;
    const x2 = to.x - to.w / 2;
    const y2 = to.y;
    if (x2 >= x1) {
      const midX = (x1 + x2) / 2;
      return `M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2} ${y2}`;
    }
    const midX = (x1 + x2) / 2;
    return `M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2} ${y2}`;
  }

  function applyTopoTransform() {
    const svg = $("topology");
    if (!svg) return;
    const viewport = svg.querySelector("#topo-viewport");
    if (!viewport) return;
    viewport.setAttribute(
      "transform",
      `translate(${state.topo.x.toFixed(2)} ${state.topo.y.toFixed(2)}) scale(${state.topo.scale.toFixed(3)})`
    );
  }

  function renderTopology() {
    const svg = $("topology");
    if (!svg || state.topo.dragging) return;
    const data = buildTopologyData();
    if (data.signature !== state.topo.signature) {
      state.topo.signature = data.signature;
      state.topo.height = data.height;
      svg.setAttribute("viewBox", `0 0 1000 ${data.height}`);
      svg.style.height = `${Math.max(340, Math.min(640, data.height))}px`;
      while (svg.firstChild) svg.removeChild(svg.firstChild);
      const viewport = svgEl("g", { id: "topo-viewport" });
      const edgeGroup = svgEl("g", { class: "topo-edges" });
      data.edges.forEach((edge) => {
        const from = data.nodeMap[edge.from];
        const to = data.nodeMap[edge.to];
        if (!from || !to) return;
        const classes = ["topo-edge"];
        if (edge.kind === "flow") classes.push("flow");
        if (edge.kind === "flow-tunnel") classes.push("flow", "flow-tunnel");
        if (edge.kind === "flow-tunnel-edge") classes.push("flow-tunnel");
        edgeGroup.appendChild(
          svgEl("path", {
            d: edgePath(from, to),
            class: classes.join(" "),
          })
        );
      });
      viewport.appendChild(edgeGroup);
      const nodeGroup = svgEl("g", { class: "topo-nodes" });
      data.nodes.forEach((node) => {
        const group = svgEl("g", {
          class: `topo-node kind-${node.kind} state-${node.state || "none"}`,
          "data-node": node.id,
        });
        group.appendChild(
          svgEl("title", null, `${node.title}${node.sub ? " · " + node.sub : ""}`)
        );
        group.appendChild(
          svgEl("rect", {
            class: "node-box",
            x: node.x - node.w / 2,
            y: node.y - node.h / 2,
            width: node.w,
            height: node.h,
            rx: node.kind === "tunnel" || node.kind === "session" || node.kind === "more" ? 11 : 12,
          })
        );
        if (node.kind === "tunnel" || node.kind === "session" || node.kind === "more") {
          group.appendChild(
            svgEl("text", {
              class: "node-sub",
              x: node.x - node.w / 2 + 9,
              y: node.y - 2,
            }, truncate(node.title, 24))
          );
          group.appendChild(
            svgEl("text", {
              class: "node-sub",
              x: node.x - node.w / 2 + 9,
              y: node.y + 10,
              "font-size": 8.5,
            }, truncate(node.sub || "", 30))
          );
        } else {
          group.appendChild(
            svgEl("circle", {
              class: "node-dot",
              cx: node.x - node.w / 2 + 14,
              cy: node.y - node.h / 2 + 16,
              r: 4,
            })
          );
          group.appendChild(
            svgEl("text", {
              class: "node-title",
              x: node.x - node.w / 2 + 25,
              y: node.y - node.h / 2 + 20,
            }, truncate(node.title, 20))
          );
          group.appendChild(
            svgEl("text", {
              class: "node-sub",
              x: node.x - node.w / 2 + 11,
              y: node.y + 4,
            }, truncate(node.sub || "", 30))
          );
          if (node.sub2) {
            group.appendChild(
              svgEl("text", {
                class: "node-sub",
                x: node.x - node.w / 2 + 11,
                y: node.y + 19,
              }, truncate(node.sub2, 32))
            );
          }
        }
        nodeGroup.appendChild(group);
      });
      viewport.appendChild(nodeGroup);
      svg.appendChild(viewport);
      applyTopoTransform();
    }
    const selected = state.topo.selected;
    svg.querySelectorAll(".topo-node").forEach((nodeEl) => {
      nodeEl.classList.toggle(
        "selected",
        Boolean(selected) && nodeEl.getAttribute("data-node") === selected
      );
    });
    renderTopoDetail(data);
  }

  function renderTopoDetail(data) {
    const el = $("topo-detail");
    if (!el) return;
    const info = data || buildTopologyData();
    const node = state.topo.selected
      ? info.nodes.find((n) => n.id === state.topo.selected)
      : null;
    if (!node) {
      el.innerHTML = `<span class="muted">${esc(t("topo_hint_full"))}</span>`;
      return;
    }
    const actions = (node.actions || [])
      .map((action) => {
        const attrs = [
          `class="btn btn-sm ${action.primary ? "btn-primary" : action.danger ? "btn-danger" : "btn-secondary"}"`,
          `type="button"`,
          `data-topo-action="${esc(action.action)}"`,
          action.machineId ? `data-id="${esc(action.machineId)}"` : "",
          action.tunnelId ? `data-tunnel-id="${esc(action.tunnelId)}"` : "",
          action.url ? `data-url="${esc(action.url)}"` : "",
          state.busy ? "disabled" : "",
        ].filter(Boolean);
        return `<button ${attrs.join(" ")}>${esc(action.label)}</button>`;
      })
      .join("");
    el.innerHTML = `
      <div class="tunnel-title">
        <span>${esc(node.title)}</span>
        <span class="owner-tag">${esc(node.kind)}</span>
        ${node.state ? `<span class="state-badge ${stateTone(node.state)}">${esc(stateLabel(node.state))}</span>` : ""}
      </div>
      <div class="muted" style="margin-top:2px">${esc(node.sub || "")}</div>
      <div class="detail-grid">
        ${(node.meta || [])
          .map(
            (entry) =>
              `<div class="detail-item"><span>${esc(entry[0])}</span><strong>${esc(
                entry[1]
              )}</strong></div>`
          )
          .join("")}
      </div>
      ${actions ? `<div class="detail-actions">${actions}</div>` : ""}`;
  }


  function zoomTopology(factor, cx, cy) {
    const old = state.topo.scale;
    const next = Math.max(0.45, Math.min(2.8, old * factor));
    if (next === old) return;
    state.topo.x = cx - ((cx - state.topo.x) * next) / old;
    state.topo.y = cy - ((cy - state.topo.y) * next) / old;
    state.topo.scale = next;
    applyTopoTransform();
  }

  function wireTopologyPointer() {
    const svg = $("topology");
    if (!svg) return;
    let drag = null;

    function clientToSvg(event) {
      try {
        const pt = svg.createSVGPoint();
        pt.x = event.clientX;
        pt.y = event.clientY;
        const ctm = svg.getScreenCTM();
        if (!ctm) return { x: 0, y: 0 };
        return pt.matrixTransform(ctm.inverse());
      } catch (err) {
        return { x: 0, y: 0 };
      }
    }

    svg.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 && event.pointerType === "mouse") return;
      const nodeEl =
        event.target && event.target.closest ? event.target.closest(".topo-node") : null;
      drag = {
        startX: event.clientX,
        startY: event.clientY,
        originX: state.topo.x,
        originY: state.topo.y,
        moved: false,
        node: nodeEl ? nodeEl.getAttribute("data-node") : null,
      };
      try {
        svg.setPointerCapture(event.pointerId);
      } catch (err) {
        /* ignore */
      }
      state.topo.dragging = false;
    });
    svg.addEventListener("pointermove", (event) => {
      if (!drag) return;
      const dx = event.clientX - drag.startX;
      const dy = event.clientY - drag.startY;
      if (!drag.moved && Math.abs(dx) + Math.abs(dy) > 4) {
        drag.moved = true;
        state.topo.dragging = true;
        svg.classList.add("dragging");
      }
      if (!drag.moved) return;
      const rect = svg.getBoundingClientRect();
      const scaleX = rect.width > 0 ? 1000 / rect.width : 1;
      const scaleY = rect.height > 0 ? state.topo.height / rect.height : 1;
      state.topo.x = drag.originX + dx * scaleX;
      state.topo.y = drag.originY + dy * scaleY;
      applyTopoTransform();
    });
    function endDrag(event) {
      if (!drag) return;
      const wasMoved = drag.moved;
      const clickedNode = drag.node;
      drag = null;
      state.topo.dragging = false;
      svg.classList.remove("dragging");
      try {
        svg.releasePointerCapture(event.pointerId);
      } catch (err) {
        /* ignore */
      }
      if (!wasMoved && clickedNode) {
        state.topo.selected =
          state.topo.selected === clickedNode ? "" : clickedNode;
        renderTopology();
      } else if (wasMoved) {
        renderTopology();
      }
    }
    svg.addEventListener("pointerup", endDrag);
    svg.addEventListener("pointercancel", endDrag);
    svg.addEventListener(
      "wheel",
      (event) => {
        event.preventDefault();
        const point = clientToSvg(event);
        const factor = event.deltaY < 0 ? 1.12 : 1 / 1.12;
        zoomTopology(factor, point.x, point.y);
      },
      { passive: false }
    );
  }


  Object.assign(A, {
    buildTopologyData,
    applyTopoTransform,
    renderTopology,
    renderTopoDetail,
    zoomTopology,
    wireTopologyPointer,
  });
})();
