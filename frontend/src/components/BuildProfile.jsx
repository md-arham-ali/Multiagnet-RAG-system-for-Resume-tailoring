import React, { useEffect, useRef, useState } from "react";
import { post, put, del } from "../api.js";
import { useFetch } from "../useFetch.js";
import Failed from "./Failed.jsx";
import SectionTracker from "./SectionTracker.jsx";
import PreviewPanel from "./PreviewPanel.jsx";
import { useAuth } from "../AuthContext.jsx";
import {
  BUILD_PROFILE_HELP, BUILD_PROFILE_HELP_ADMIN, BUILD_PROFILE_SAVED, BUILD_PROFILE_SAVED_ADMIN,
  ENTRY_GONE_OTHERS, BUILD_PROFILE_GAP_NOTE, BUILD_PROFILE_GAP_TAG, BUILD_PROFILE_NOT_YOURS, ENTRY_DELETE,
  ENTRY_DELETE_CONFIRM, ENTRY_DELETE_CONFIRM_OTHERS, ENTRY_DELETE_YES, ENTRY_DELETE_NO, ENTRY_GONE_ON_SAVE,
} from "../copy.js";

// The conversational knowledge-base feeder. One question, one answer, one
// entry. Answers build a structured record (live preview on the right); a
// confirmed entry is written to the profile store automatically.
const SECTIONS = [
  {
    id: "projects", label: "Projects",
    questions: [
      { key: "title", q: "What did you build in your last project?" },
      { key: "problem", q: "What problem did it solve?" },
      { key: "tools", q: "Which tools, languages or frameworks did you use?", list: true },
      { key: "outcome", q: "What measurable result did it produce?" },
      { key: "skills_demonstrated", q: "Which skills does this project prove?", list: true },
    ],
  },
  {
    id: "skills", label: "Skills",
    questions: [
      { key: "name", q: "Name one skill you want on record." },
      { key: "proficiency", q: "How strong are you at it — beginner, intermediate or advanced?" },
      { key: "years_of_experience", q: "How long have you used it?" },
      { key: "evidence", q: "Where have you used it — give one concrete example." },
    ],
  },
  {
    id: "achievements", label: "Achievements",
    questions: [
      { key: "title", q: "What is one achievement you are proud of?" },
      { key: "impact", q: "What changed because of it?" },
      { key: "date", q: "When was this?" },
    ],
  },
  {
    id: "education", label: "Education",
    questions: [
      { key: "institution", q: "Where did you study?" },
      { key: "degree", q: "What degree or program?" },
      { key: "end_date", q: "When did — or will — you finish?" },
      { key: "coursework", q: "Which courses mattered most?", list: true },
    ],
  },
  {
    id: "internships", label: "Internships",
    questions: [
      { key: "company", q: "Where did you intern or work?" },
      { key: "role", q: "What was your role?" },
      { key: "summary", q: "What did you actually do there?" },
      { key: "achievements", q: "What is one result you delivered?", list: true },
    ],
  },
  {
    id: "extras", label: "Extras",
    questions: [
      { key: "activity_name", q: "What do you do outside work or study?" },
      { key: "role", q: "What is your role in it?" },
      { key: "description", q: "What have you done there worth mentioning?" },
    ],
  },
];

export default function BuildProfile({ active, deletedAccounts = 0, deletedId }) {
  // The list is owner-scoped server-side: the admin gets every account's
  // entries, anyone else only their own. The wording follows (copy.js).
  const { identity } = useAuth();
  const isAdmin = identity?.role === "admin";
  const [sectionIdx, setSectionIdx] = useState(0);
  const [doneIds, setDoneIds] = useState([]);
  const [exchanges, setExchanges] = useState([]); // answered {key,q,a} for this entry
  const [editingIdx, setEditingIdx] = useState(null);
  const [entryId, setEntryId] = useState(null); // set when re-editing a saved entry
  // Entries saved in earlier sessions, not just this one. Without this the
  // edit button below only ever reached what you had typed since the last page
  // load — and editing is the only path that re-embeds a correction into the
  // profile collection, so a reload made your own entries uncorrectable.
  const { data: stored, error: loadError, reload } = useFetch("/profile/entries", { active, once: false });
  const [saved, setSaved] = useState([]);
  const [input, setInput] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState(null);
  const [confirmId, setConfirmId] = useState(null); // the row asking "delete?"
  const [deletingId, setDeletingId] = useState(null);
  const [deleteError, setDeleteError] = useState(null);
  const removedRef = useRef(new Set()); // deleted here: a late fetch must not bring one back
  const entryIdRef = useRef(null); // the entry in the form now, for a delete that lands later
  entryIdRef.current = entryId;
  const [listNotice, setListNotice] = useState(null);
  const inputRef = useRef(null);
  const savedSinceRef = useRef(new Set()); // saved here since the list was last asked for
  const entryOwnerRef = useRef(null); // the open entry's account: its row may leave the list

  const section = SECTIONS[sectionIdx];
  const qIdx = editingIdx ?? exchanges.length;
  const finished = editingIdx === null && exchanges.length === section.questions.length;
  const question = finished ? null : section.questions[qIdx];

  // build the structured record from the answers so far
  const record = {};
  for (const ex of exchanges) {
    const spec = section.questions.find((s) => s.key === ex.key);
    if (ex.a === "") continue; // a question this entry never had an answer to
    record[ex.key] = spec?.list ? ex.a.split(",").map((s) => s.trim()).filter(Boolean) : ex.a;
  }

  useEffect(() => inputRef.current?.focus(), [qIdx, sectionIdx]);

  useEffect(() => {
    savedSinceRef.current.clear(); // the read that starts now includes them
  }, [active, deletedAccounts]);

  useEffect(() => {
    if (!stored?.entries) return;
    // The server's list replaces ours, so an entry edited or deleted elsewhere
    // doesn't linger. A save made while it was in flight is kept: it is newer.
    setSaved((prev) => {
      const newer = prev.filter((e) => savedSinceRef.current.has(e.id));
      const mine = new Set(newer.map((e) => e.id));
      return [...stored.entries.filter((e) => !mine.has(e.id) && !removedRef.current.has(e.id)), ...newer];
    });
  }, [stored]);

  // The admin's list holds every account's entries: drop the deleted one's, and
  // one of theirs open in the form. If the delete got no answer and did not
  // happen, the fetch brings the rows back.
  useEffect(() => {
    if (!deletedAccounts) return;
    if (entryId && entryOwnerRef.current === deletedId) {
      setEntryId(null);
      setEditingIdx(null);
      setExchanges([]);
      setInput("");
      setSaveError(null);
    }
    setSaved((prev) => prev.filter((e) => e.owner !== deletedId));
    reload();
  }, [deletedAccounts]); // eslint-disable-line react-hooks/exhaustive-deps

  const submit = () => {
    if (!input.trim()) return;
    const entry = { key: question.key, q: question.q, a: input.trim() };
    setExchanges((prev) => {
      const next = [...prev];
      if (editingIdx !== null) next[editingIdx] = entry;
      else next.push(entry);
      return next;
    });
    setEditingIdx(null);
    setInput("");
  };

  const save = async () => {
    const body = { section: section.id, record };
    setSaving(true);
    setSaveError(null);
    try {
      const res = entryId
        ? await put(`/profile/entries/${entryId}`, body)
        : await post("/profile/entries", body);
      savedSinceRef.current.add(res.id);
      setSaved((prev) => [...prev.filter((e) => e.id !== res.id), { ...res, section: section.id }]);
      setExchanges([]);
      setEntryId(null);
    } catch (err) {
      // Without this the form silently freezes: nothing clears, and the Save
      // button stays live as though it had never been pressed.
      if (err.status === 404 && entryId) {
        const others = isAdmin && entryOwnerRef.current !== identity?.profile_id;
        drop(entryId);
        setEntryId(null);
        if (others) {
          setExchanges([]);
          setListNotice(ENTRY_GONE_OTHERS);
        } else {
          setSaveError(ENTRY_GONE_ON_SAVE);
        }
      } else {
        setSaveError(err.status === 403 ? BUILD_PROFILE_NOT_YOURS : err.detail || err.message || "could not save this entry");
      }
    } finally {
      setSaving(false);
    }
  };

  const drop = (id) => {
    removedRef.current.add(id);
    setSaved((prev) => prev.filter((e) => e.id !== id));
  };

  const removeEntry = async (id) => {
    setDeletingId(id);
    setDeleteError(null);
    try {
      await del(`/profile/entries/${encodeURIComponent(id)}`);
    } catch (err) {
      // 404: already deleted, which is what was asked for.
      if (err.status !== 404) {
        setDeleteError(err.status === 403 ? BUILD_PROFILE_NOT_YOURS : err.detail || err.message || "could not delete");
        setDeletingId(null);
        return;
      }
    }
    drop(id);
    setConfirmId(null);
    setDeletingId(null);
    // It was open in the form: that copy has nothing to update any more.
    if (id === entryIdRef.current) {
      setEntryId(null);
      setExchanges([]);
      setEditingIdx(null);
      setSaveError(null);
    }
  };

  const nextSection = () => {
    setDoneIds((d) => [...new Set([...d, section.id])]);
    setSectionIdx((i) => Math.min(i + 1, SECTIONS.length - 1));
    setExchanges([]);
    setEntryId(null);
    setEditingIdx(null);
  };

  const editSaved = (entry) => {
    const sIdx = SECTIONS.findIndex((s) => s.id === entry.section);
    // Stored entries now come from disk, so a section this build does not know
    // about is reachable — ignore the click rather than throw on SECTIONS[-1].
    if (sIdx === -1) return;
    const sec = SECTIONS[sIdx];
    setSectionIdx(sIdx);
    // One exchange per question, in order: the form is positional, so an entry
    // made elsewhere with a key missing would otherwise ask the wrong question and
    // store the answer under the wrong key. A missing answer is "" and is asked.
    const rebuilt = sec.questions.map((s) => {
      const v = entry.record[s.key];
      return { key: s.key, q: s.q, a: v == null ? "" : Array.isArray(v) ? v.join(", ") : String(v) };
    });
    const gap = rebuilt.findIndex((x) => x.a === "");
    setExchanges(rebuilt);
    setEntryId(entry.id);
    entryOwnerRef.current = entry.owner;
    setEditingIdx(gap === -1 ? null : gap);
    setSaveError(null);
    setListNotice(null);
  };

  return (
    <div className="p-4 md:p-6 max-w-5xl space-y-4">
      <div className="flex items-baseline justify-between">
        <h1 className="text-[15px] text-[#d7d9de]">Build Profile</h1>
        <span className="text-[11px] text-[#5c5f66]">{isAdmin ? BUILD_PROFILE_HELP_ADMIN : BUILD_PROFILE_HELP}</span>
      </div>

      <SectionTracker sections={SECTIONS} currentIdx={sectionIdx} doneIds={doneIds} />

      <div className="grid grid-cols-1 md:grid-cols-[1fr_300px] gap-4 items-start">
        {/* the conversation: system asks left, you answer right; click an answer to change it */}
        <div className="border border-[#26282e] bg-[#131518] rounded p-4 space-y-3">
          {exchanges.map((ex, i) => (
            <div key={i} className={editingIdx === i ? "opacity-50" : ""}>
              <div className="text-[12px] text-[#85888f]">{ex.q}</div>
              <button
                onClick={() => { setEditingIdx(i); setInput(ex.a); }}
                title="click to edit"
                className="block ml-auto text-right text-[13px] text-[#d7d9de] hover:text-white mt-1 max-w-[85%]"
              >
                {ex.a}
              </button>
            </div>
          ))}

          {question && (
            <div>
              <div className="text-[13px] text-[#d7d9de]">{question.q}</div>
              {question.list && <div className="text-[11px] text-[#5c5f66] mt-0.5">separate with commas</div>}
              <div className="flex gap-2 mt-2">
                <input
                  ref={inputRef}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && submit()}
                  className="flex-1 bg-[#0b0c0e] border border-[#26282e] rounded px-2 py-1.5 text-[13px] outline-none focus:border-[#3a3d44]"
                />
                <button
                  onClick={submit}
                  disabled={!input.trim()}
                  className="px-3 rounded bg-[#d7d9de] text-[#0b0c0e] text-[13px] hover:bg-white disabled:opacity-40"
                >
                  ↵
                </button>
              </div>
            </div>
          )}

          {finished && (
            <div className="flex items-center gap-3 pt-2 border-t border-[#26282e]">
              <button
                onClick={save}
                disabled={saving || (!!entryId && deletingId === entryId)}
                className="px-4 py-1.5 rounded bg-[#d7d9de] text-[#0b0c0e] text-[13px] hover:bg-white disabled:opacity-40"
              >
                {saving ? "saving…" : entryId ? "Update entry" : "Save entry"}
              </button>
              <span className="text-[11px] text-[#5c5f66]">check the preview first — click any answer to change it</span>
              {saveError && <span className="text-[11px] text-[#f87171]">{saveError}</span>}
            </div>
          )}

          {!finished && exchanges.length === 0 && saved.some((e) => e.section === section.id) && (
            <div className="text-[11px] text-[#5c5f66]">adding another entry under {section.label}</div>
          )}

          {exchanges.length === 0 && (
            <div className="pt-2 border-t border-[#26282e] flex gap-3">
              {sectionIdx < SECTIONS.length - 1 && (
                <button onClick={nextSection} className="text-[12px] text-[#85888f] hover:text-[#d7d9de] underline">
                  skip to {SECTIONS[sectionIdx + 1].label} →
                </button>
              )}
            </div>
          )}
        </div>

        <PreviewPanel section={section.id} record={record} savedCount={saved.length} isAdmin={isAdmin} />
      </div>

      {loadError && (
        <Failed error={loadError} onRetry={reload} what="load the saved entries" />
      )}

      {saved.length > 0 && (
        <div className="border border-[#26282e] bg-[#131518] rounded p-3">
          <div className="text-[12px] text-[#85888f] mb-2">
            {isAdmin ? BUILD_PROFILE_SAVED_ADMIN : BUILD_PROFILE_SAVED}{" "}
            <span className="text-[#5c5f66]">· edit to correct one, delete to remove it</span>
          </div>
          {saved.map((e) => (
            <React.Fragment key={e.id}>
            <div className="flex items-center gap-3 py-0.5 text-[12px]">
              <span className="text-[#5c5f66] w-24">{e.section}</span>
              <span className="text-[#d7d9de] flex-1 truncate">
                {e.record?.title ||
                  e.record?.name ||
                  e.record?.institution ||
                  e.record?.company ||
                  e.record?.activity_name ||
                  (e.section === "gap_answers" ? e.record?.requirement : null) ||
                  "(untitled entry)"}
              </span>
              {e.index_error && (
                <span className="text-[#e8b44c] shrink-0" title={e.index_error}>
                  saved, not searchable yet
                </span>
              )}
              {/* A section this form has no questions for (a checkpoint answer) can't be edited here. */}
              {SECTIONS.some((s) => s.id === e.section) ? (
                <button
                  onClick={() => editSaved(e)}
                  disabled={deletingId === e.id}
                  className="text-[#5c5f66] hover:text-[#d7d9de] underline disabled:opacity-40"
                >
                  edit
                </button>
              ) : (
                <span className="text-[#5c5f66] shrink-0">{BUILD_PROFILE_GAP_TAG}</span>
              )}
              {/* Not while a save is in flight: it could be of this very entry. */}
              <button
                onClick={() => { setConfirmId(e.id); setDeleteError(null); }}
                disabled={saving || !!deletingId}
                className="text-[#5c5f66] hover:text-[#f87171] underline shrink-0 disabled:opacity-40"
              >
                {ENTRY_DELETE}
              </button>
            </div>
            {confirmId === e.id && (
              <div className="flex flex-wrap items-center gap-3 py-1 text-[12px]">
                <span className="text-[#e8b44c]">
                  {isAdmin && e.owner !== identity?.profile_id ? ENTRY_DELETE_CONFIRM_OTHERS : ENTRY_DELETE_CONFIRM}
                </span>
                <button
                  onClick={() => removeEntry(e.id)}
                  disabled={saving || !!deletingId}
                  className="px-2.5 py-0.5 rounded border border-[#f87171]/40 text-[#f87171] hover:bg-[#f87171]/10 disabled:opacity-40"
                >
                  {deletingId === e.id ? "deleting…" : ENTRY_DELETE_YES}
                </button>
                <button
                  onClick={() => setConfirmId(null)}
                  disabled={!!deletingId}
                  className="px-2.5 py-0.5 rounded border border-[#26282e] text-[#85888f] hover:text-[#d7d9de] disabled:opacity-40"
                >
                  {ENTRY_DELETE_NO}
                </button>
                {deleteError && <span className="text-[#f87171]">{deleteError}</span>}
              </div>
            )}
            </React.Fragment>
          ))}
        </div>
      )}

      {listNotice && <div className="text-[12px] text-[#e8b44c]">{listNotice}</div>}

      {/* Shown with or without a list: a user looking for their checkpoint
          answers should learn where they are and why there is no edit. */}
      <div className="text-[11px] text-[#5c5f66]">{BUILD_PROFILE_GAP_NOTE}</div>
    </div>
  );
}
