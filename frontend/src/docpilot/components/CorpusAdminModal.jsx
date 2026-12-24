import React, { useEffect, useState } from "react";
import { apiRequest } from "../api.js";

export default function CorpusAdminModal({
  open,
  onClose,
  workspaces,
  activeWorkspace,
  onSelectWorkspace,
  onWorkspacesUpdated,
  onDocumentsRefresh,
}) {
  const persona = localStorage.getItem("pilotmaster_persona") || "normal";
  const isWorkspaceAdmin = activeWorkspace?.role === "admin" && persona !== "member";
  const canCreateWorkspace = persona === "admin" || (persona !== "member" && activeWorkspace?.role === "admin");
  const [tab, setTab] = useState(isWorkspaceAdmin ? "datasets" : "discover"); // "datasets" | "members" | "discover" | "create"
  const [newWsName, setNewWsName] = useState("");
  const [newWsVisibility, setNewWsVisibility] = useState("private");
  const [creatingWs, setCreatingWs] = useState(false);

  // Members & requests state
  const [members, setMembers] = useState([]);
  const [pendingRequests, setPendingRequests] = useState([]);
  const [discoverList, setDiscoverList] = useState([]);
  const [userQuery, setUserQuery] = useState("");
  const [userResults, setUserResults] = useState([]);
  const [inviteRole, setInviteRole] = useState("member");

  // Dataset connector state
  const [preset, setPreset] = useState("sec_edgar");
  const [datasetId, setDatasetId] = useState("eloukas/edgar-corpus");
  const [textColumn, setTextColumn] = useState("section_1");
  const [metaColumns, setMetaColumns] = useState("year,cik");
  const [limit, setLimit] = useState(500);
  const [schemaPreview, setSchemaPreview] = useState(null);
  const [statusMsg, setStatusMsg] = useState("");
  const [ingestProgress, setIngestProgress] = useState(null);
  const [busy, setBusy] = useState(false);

  const pollIngestStatus = async (wsId) => {
    if (!wsId) return;
    try {
      const st = await apiRequest(`/workspaces/${wsId}/datasets/status`);
      if (st && st.status) {
        setIngestProgress((prev) => {
          if (prev?.status === "running" && st.status === "completed") {
            onDocumentsRefresh?.();
          }
          return st;
        });
      }
    } catch {
      // ignore
    }
  };

  const loadDiscover = async () => {
    try {
      const rows = await apiRequest("/workspaces/discover");
      if (Array.isArray(rows)) setDiscoverList(rows);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    if (!open) return;
    loadDiscover();
    if (!activeWorkspace) return;
    apiRequest(`/workspaces/${activeWorkspace.id}/members`)
      .then((data) => {
        if (Array.isArray(data)) setMembers(data);
      })
      .catch(() => {});
    apiRequest(`/workspaces/${activeWorkspace.id}/requests`)
      .then((data) => {
        if (Array.isArray(data)) setPendingRequests(data);
      })
      .catch(() => setPendingRequests([]));
    pollIngestStatus(activeWorkspace.id);
  }, [open, activeWorkspace]);

  useEffect(() => {
    if (!open || !activeWorkspace?.id || ingestProgress?.status !== "running") return;
    const id = setInterval(() => pollIngestStatus(activeWorkspace.id), 1500);
    return () => clearInterval(id);
  }, [open, activeWorkspace?.id, ingestProgress?.status]);

  if (!open) return null;

  const handleCreateWorkspace = async (e) => {
    e.preventDefault();
    if (!newWsName.trim() || creatingWs) return;
    setCreatingWs(true);
    setStatusMsg("");
    try {
      const created = await apiRequest("/workspaces/", "POST", {
        name: newWsName.trim(),
        mode: "corpus",
        visibility: newWsVisibility,
      });
      if (created?.id) {
        setNewWsName("");
        await onWorkspacesUpdated?.(created);
        setTab("datasets");
        setStatusMsg(`Workspace "${created.name}" created.`);
      }
    } catch (err) {
      setStatusMsg(err.message || "Failed to create workspace.");
    } finally {
      setCreatingWs(false);
    }
  };

  const handleUserSearch = async (val) => {
    setUserQuery(val);
    if (!val.trim()) {
      setUserResults([]);
      return;
    }
    try {
      const rows = await apiRequest(`/workspaces/users/search?q=${encodeURIComponent(val.trim())}`);
      if (Array.isArray(rows)) setUserResults(rows);
    } catch {
      setUserResults([]);
    }
  };

  const handleAddMember = async (userId) => {
    if (!activeWorkspace) return;
    setStatusMsg("");
    try {
      await apiRequest(`/workspaces/${activeWorkspace.id}/members`, "POST", {
        user_id: userId,
        role: inviteRole,
        acl_groups: ["all", inviteRole],
      });
      const updated = await apiRequest(`/workspaces/${activeWorkspace.id}/members`);
      if (Array.isArray(updated)) setMembers(updated);
      setStatusMsg("Workspace member updated.");
    } catch (err) {
      setStatusMsg(err.message || "Only Corpus Admins can add members.");
    }
  };

  const handleFollowWorkspace = async (ws) => {
    setStatusMsg("");
    try {
      await apiRequest(`/workspaces/${ws.id}/follow`, "POST");
      setStatusMsg(`Joined public workspace "${ws.name}".`);
      await loadDiscover();
      await onWorkspacesUpdated?.(ws);
    } catch (err) {
      setStatusMsg(err.message || "Could not follow workspace.");
    }
  };

  const handleRequestAccess = async (ws) => {
    setStatusMsg("");
    try {
      await apiRequest(`/workspaces/${ws.id}/request-access`, "POST", {
        requested_role: "member",
      });
      setStatusMsg(`Access request sent for "${ws.name}".`);
      await loadDiscover();
    } catch (err) {
      setStatusMsg(err.message || "Could not send request.");
    }
  };

  const handleDecideRequest = async (reqId, decision) => {
    if (!activeWorkspace) return;
    setStatusMsg("");
    try {
      await apiRequest(`/workspaces/${activeWorkspace.id}/requests/${reqId}/decide`, "POST", {
        decision,
        acl_groups: ["all", "member"],
      });
      setPendingRequests((prev) => prev.filter((r) => r.request_id !== reqId));
      const updated = await apiRequest(`/workspaces/${activeWorkspace.id}/members`);
      if (Array.isArray(updated)) setMembers(updated);
      setStatusMsg(`Request ${decision}.`);
    } catch (err) {
      setStatusMsg(err.message || "Action failed.");
    }
  };

  const handlePresetChange = (val) => {
    setPreset(val);
    setSchemaPreview(null);
    if (val === "sec_edgar") {
      setDatasetId("eloukas/edgar-corpus");
      setTextColumn("section_1");
      setMetaColumns("year,cik");
    } else if (val === "uap_gov") {
      setDatasetId("reducto/ufocr");
      setTextColumn("content");
      setMetaColumns("agency,filename,page");
    } else if (val === "nuforc") {
      setDatasetId("jason1966/NUFORC_ufo-sightings");
      setTextColumn("comments");
      setMetaColumns("state,year,shape");
    } else if (val === "wikipedia") {
      setDatasetId("wikimedia/wikipedia");
      setTextColumn("text");
      setMetaColumns("title");
    } else {
      setDatasetId("");
      setTextColumn("text");
      setMetaColumns("");
    }
  };

  const handleInspectDataset = async () => {
    if (!activeWorkspace || !datasetId.trim() || busy) return;
    setBusy(true);
    setStatusMsg("");
    try {
      const res = await apiRequest(`/workspaces/${activeWorkspace.id}/datasets/inspect`, "POST", {
        dataset_id: datasetId.trim(),
      });
      if (res?.columns) {
        setSchemaPreview(res);
        setTextColumn(res.suggested_text_column || "text");
        setMetaColumns((res.suggested_metadata_columns || []).join(","));
      } else {
        setStatusMsg(res?.detail || "Inspection failed.");
      }
    } catch (err) {
      setStatusMsg(err.message || "Could not inspect dataset.");
    } finally {
      setBusy(false);
    }
  };

  const handleStartIngestion = async () => {
    if (!activeWorkspace || busy) return;
    setBusy(true);
    setStatusMsg("");
    try {
      const res = await apiRequest(`/workspaces/${activeWorkspace.id}/datasets/ingest`, "POST", {
        preset,
        dataset_id: datasetId.trim() || null,
        text_column: textColumn.trim() || "text",
        metadata_columns: metaColumns
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        limit: Number(limit) || 500,
      });
      setStatusMsg(`Streaming ingestion queued (${res.limit} records) into "${activeWorkspace.name}".`);
      setIngestProgress({
        status: "running",
        phase: "streaming",
        percent: 5,
        processed: 0,
        total: res.limit,
        message: `Streaming up to ${res.limit} records from Hugging Face...`,
      });
      setTimeout(() => pollIngestStatus(activeWorkspace.id), 1000);
    } catch (err) {
      setStatusMsg(err.message || "Failed to start ingestion (Corpus Admin required).");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(2, 6, 23, 0.78)",
        backdropFilter: "blur(6px)",
        zIndex: 1000,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: "16px",
      }}
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          width: "100%",
          maxWidth: "660px",
          background: "#0f172a",
          border: "1px solid rgba(148, 163, 184, 0.2)",
          borderRadius: "16px",
          padding: "20px",
          color: "#f8fafc",
          maxHeight: "88vh",
          overflowY: "auto",
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "14px" }}>
          <div>
            <h3 style={{ margin: 0, fontSize: "16px", fontWeight: 700 }}>Corpus Workspace Admin</h3>
            <span style={{ fontSize: "12px", color: "#94a3b8" }}>
              Active: {activeWorkspace ? `${activeWorkspace.name} (${activeWorkspace.role})` : "None"}
            </span>
          </div>
          <button
            type="button"
            onClick={onClose}
            style={{
              background: "rgba(255,255,255,0.06)",
              border: "none",
              color: "#cbd5e1",
              borderRadius: "8px",
              padding: "6px 10px",
              cursor: "pointer",
            }}
          >
            ✕
          </button>
        </div>

        <div style={{ display: "flex", gap: "8px", marginBottom: "16px" }}>
          {[
            ...(isWorkspaceAdmin
              ? [
                  { id: "datasets", label: "Connect Dataset" },
                  { id: "members", label: `Members & ACLs${pendingRequests.length ? ` (${pendingRequests.length})` : ""}` },
                ]
              : []),
            { id: "discover", label: "Discover" },
            ...(canCreateWorkspace ? [{ id: "create", label: "+ New Workspace" }] : []),
          ].map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setTab(t.id)}
              style={{
                padding: "7px 12px",
                borderRadius: "8px",
                border: "none",
                cursor: "pointer",
                fontSize: "12px",
                fontWeight: 600,
                background: tab === t.id ? "#2563eb" : "rgba(255,255,255,0.06)",
                color: "#fff",
              }}
            >
              {t.label}
            </button>
          ))}
        </div>

        {statusMsg && (
          <div
            style={{
              padding: "8px 12px",
              borderRadius: "8px",
              background: "rgba(59, 130, 246, 0.14)",
              border: "1px solid rgba(59, 130, 246, 0.35)",
              fontSize: "12px",
              marginBottom: "12px",
            }}
          >
            {statusMsg}
          </div>
        )}

        {ingestProgress && ingestProgress.status !== "idle" && (
          <div
            style={{
              padding: "10px 12px",
              borderRadius: "8px",
              background: "rgba(15, 23, 42, 0.9)",
              border:
                ingestProgress.status === "error"
                  ? "1px solid rgba(239, 68, 68, 0.45)"
                  : ingestProgress.status === "completed"
                  ? "1px solid rgba(16, 185, 129, 0.45)"
                  : "1px solid rgba(59, 130, 246, 0.35)",
              marginBottom: "12px",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", fontSize: "12px", marginBottom: "6px" }}>
              <span style={{ color: "#e2e8f0", fontWeight: 600 }}>
                {ingestProgress.message || "Processing..."}
              </span>
              <span style={{ color: "#93c5fd", fontWeight: 700 }}>
                {ingestProgress.percent ?? 0}%
              </span>
            </div>
            <div style={{ width: "100%", height: "7px", borderRadius: "999px", background: "rgba(255,255,255,0.08)", overflow: "hidden" }}>
              <div
                style={{
                  width: `${Math.min(100, Math.max(0, ingestProgress.percent || 0))}%`,
                  height: "100%",
                  background:
                    ingestProgress.status === "error"
                      ? "#ef4444"
                      : ingestProgress.status === "completed"
                      ? "#10b981"
                      : "linear-gradient(90deg, #3b82f6, #8b5cf6)",
                  transition: "width 0.35s ease",
                }}
              />
            </div>
          </div>
        )}

        {tab === "datasets" && activeWorkspace && (
          <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
            <label style={{ fontSize: "12px", color: "#94a3b8" }}>Preset or Custom Hugging Face Dataset</label>
            <select
              value={preset}
              onChange={(e) => handlePresetChange(e.target.value)}
              style={{ padding: "8px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
            >
              <option value="sec_edgar">SEC 10-K Filings (eloukas/edgar-corpus)</option>
              <option value="uap_gov">Declassified Gov UAP Files (reducto/ufocr)</option>
              <option value="nuforc">NUFORC Witness Sightings (jason1966/NUFORC_ufo-sightings)</option>
              <option value="wikipedia">English Wikipedia (wikimedia/wikipedia)</option>
              <option value="custom">Custom Hugging Face Dataset ID</option>
            </select>

            <div style={{ display: "flex", gap: "8px" }}>
              <input
                type="text"
                value={datasetId}
                onChange={(e) => setDatasetId(e.target.value)}
                placeholder="e.g. pile-of-law/pile-of-law"
                style={{ flex: 1, padding: "8px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
              />
              <button
                type="button"
                onClick={handleInspectDataset}
                disabled={busy}
                style={{ padding: "8px 12px", borderRadius: "8px", background: "rgba(255,255,255,0.1)", color: "#fff", border: "none", cursor: "pointer", fontSize: "12px" }}
              >
                Inspect Schema
              </button>
            </div>

            {schemaPreview && (
              <div style={{ padding: "8px", borderRadius: "8px", background: "#020617", fontSize: "11px", color: "#cbd5e1" }}>
                <div><b>Detected Columns:</b> {schemaPreview.columns.join(", ")}</div>
              </div>
            )}

            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 100px", gap: "8px" }}>
              <div>
                <label style={{ fontSize: "11px", color: "#94a3b8" }}>Text Column</label>
                <input
                  type="text"
                  value={textColumn}
                  onChange={(e) => setTextColumn(e.target.value)}
                  style={{ width: "100%", padding: "7px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
                />
              </div>
              <div>
                <label style={{ fontSize: "11px", color: "#94a3b8" }}>Metadata Columns</label>
                <input
                  type="text"
                  value={metaColumns}
                  onChange={(e) => setMetaColumns(e.target.value)}
                  style={{ width: "100%", padding: "7px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
                />
              </div>
              <div>
                <label style={{ fontSize: "11px", color: "#94a3b8" }}>Limit</label>
                <input
                  type="number"
                  value={limit}
                  onChange={(e) => setLimit(e.target.value)}
                  style={{ width: "100%", padding: "7px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
                />
              </div>
            </div>

            <button
              type="button"
              onClick={handleStartIngestion}
              disabled={busy}
              style={{ padding: "10px", borderRadius: "8px", background: "#2563eb", color: "#fff", border: "none", cursor: "pointer", fontWeight: 600 }}
            >
              {busy ? "Working..." : "Start Streaming Ingestion"}
            </button>
          </div>
        )}

        {tab === "members" && activeWorkspace && (
          <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
            <div style={{ display: "flex", gap: "8px" }}>
              <input
                type="text"
                value={userQuery}
                onChange={(e) => handleUserSearch(e.target.value)}
                placeholder="Search users by username or email..."
                style={{ flex: 1, padding: "8px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
              />
              <select
                value={inviteRole}
                onChange={(e) => setInviteRole(e.target.value)}
                style={{ padding: "8px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
              >
                <option value="member">Member</option>
                <option value="admin">Admin</option>
              </select>
            </div>

            {userResults.length > 0 && (
              <div style={{ display: "flex", flexDirection: "column", gap: "4px", background: "#020617", padding: "8px", borderRadius: "8px" }}>
                {userResults.map((u) => (
                  <div key={u.id} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: "12px" }}>
                    <span>{u.username} ({u.email})</span>
                    <button
                      type="button"
                      onClick={() => handleAddMember(u.id)}
                      style={{ padding: "4px 8px", borderRadius: "6px", background: "#2563eb", color: "#fff", border: "none", cursor: "pointer", fontSize: "11px" }}
                    >
                      Add
                    </button>
                  </div>
                ))}
              </div>
            )}

            {pendingRequests.length > 0 && (
              <div style={{ marginTop: "8px", padding: "10px", background: "rgba(245,158,11,0.08)", border: "1px solid rgba(245,158,11,0.28)", borderRadius: "8px" }}>
                <div style={{ fontSize: "12px", fontWeight: 700, color: "#fbbf24", marginBottom: "6px" }}>
                  Pending Access Requests ({pendingRequests.length})
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
                  {pendingRequests.map((r) => (
                    <div key={r.request_id} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: "12px" }}>
                      <span>{r.username} ({r.email})</span>
                      <div style={{ display: "flex", gap: "6px" }}>
                        <button
                          type="button"
                          onClick={() => handleDecideRequest(r.request_id, "approved")}
                          style={{ padding: "4px 8px", borderRadius: "6px", background: "#10b981", color: "#fff", border: "none", cursor: "pointer", fontSize: "11px", fontWeight: 600 }}
                        >
                          Approve
                        </button>
                        <button
                          type="button"
                          onClick={() => handleDecideRequest(r.request_id, "rejected")}
                          style={{ padding: "4px 8px", borderRadius: "6px", background: "#ef4444", color: "#fff", border: "none", cursor: "pointer", fontSize: "11px", fontWeight: 600 }}
                        >
                          Reject
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            <div style={{ fontSize: "12px", fontWeight: 600, marginTop: "6px" }}>Current Members ({members.length})</div>
            <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
              {members.map((m) => (
                <div key={m.user_id} style={{ display: "flex", justifyContent: "space-between", padding: "6px 10px", background: "#1e293b", borderRadius: "8px", fontSize: "12px" }}>
                  <span>{m.username} ({m.email})</span>
                  <span style={{ color: m.role === "admin" ? "#60a5fa" : "#94a3b8", fontWeight: 600 }}>{m.role.toUpperCase()}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {tab === "discover" && (
          <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
            {discoverList.length === 0 ? (
              <div style={{ fontSize: "12px", color: "#94a3b8", padding: "12px", textAlign: "center" }}>
                No workspaces available yet.
              </div>
            ) : (
              discoverList.map((ws) => (
                <div key={ws.id} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", padding: "8px 12px", background: "#1e293b", borderRadius: "8px", fontSize: "12px" }}>
                  <div>
                    <div style={{ fontWeight: 600 }}>
                      {ws.name}{" "}
                      <span style={{ fontSize: "10px", padding: "2px 6px", borderRadius: "6px", background: ws.visibility === "public" ? "rgba(16,185,129,0.2)" : "rgba(148,163,184,0.2)", color: ws.visibility === "public" ? "#6ee7b7" : "#cbd5e1" }}>
                        {ws.visibility.toUpperCase()}
                      </span>
                    </div>
                    <div style={{ fontSize: "11px", color: "#94a3b8" }}>{ws.slug}</div>
                  </div>
                  {ws.membership_status === "member" ? (
                    <button
                      type="button"
                      onClick={() => onSelectWorkspace?.(ws)}
                      style={{ padding: "5px 10px", borderRadius: "6px", background: "rgba(59,130,246,0.22)", color: "#93c5fd", border: "none", cursor: "pointer", fontSize: "11px", fontWeight: 600 }}
                    >
                      Joined ({ws.role})
                    </button>
                  ) : ws.membership_status === "pending" ? (
                    <span style={{ fontSize: "11px", color: "#fbbf24", fontWeight: 600 }}>Pending Approval</span>
                  ) : ws.visibility === "public" ? (
                    <button
                      type="button"
                      onClick={() => handleFollowWorkspace(ws)}
                      style={{ padding: "5px 10px", borderRadius: "6px", background: "#10b981", color: "#fff", border: "none", cursor: "pointer", fontSize: "11px", fontWeight: 600 }}
                    >
                      + Follow
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() => handleRequestAccess(ws)}
                      style={{ padding: "5px 10px", borderRadius: "6px", background: "#2563eb", color: "#fff", border: "none", cursor: "pointer", fontSize: "11px", fontWeight: 600 }}
                    >
                      Request Access
                    </button>
                  )}
                </div>
              ))
            )}
          </div>
        )}

        {tab === "create" && (
          <form onSubmit={handleCreateWorkspace} style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
            <label style={{ fontSize: "12px", color: "#94a3b8" }}>Organization / Corpus Workspace Name</label>
            <input
              type="text"
              required
              value={newWsName}
              onChange={(e) => setNewWsName(e.target.value)}
              placeholder="e.g. Acme Legal & Financial Corpus"
              style={{ padding: "8px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
            />
            <label style={{ fontSize: "12px", color: "#94a3b8" }}>Visibility</label>
            <select
              value={newWsVisibility}
              onChange={(e) => setNewWsVisibility(e.target.value)}
              style={{ padding: "8px", borderRadius: "8px", background: "#1e293b", color: "#fff", border: "1px solid rgba(255,255,255,0.12)" }}
            >
              <option value="private">Private (Requires Admin Approval / Invite)</option>
              <option value="public">Public (Anyone Can Follow &amp; Query)</option>
            </select>
            <button
              type="submit"
              disabled={creatingWs}
              style={{ padding: "10px", borderRadius: "8px", background: "#2563eb", color: "#fff", border: "none", cursor: "pointer", fontWeight: 600 }}
            >
              {creatingWs ? "Creating..." : "Create Unlimited Corpus Workspace"}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}

