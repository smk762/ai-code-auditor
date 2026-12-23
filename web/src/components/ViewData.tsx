"use client";
// "View data": a link that opens a table in a window over the page, with CSV and JSON downloads of the same rows.
// It is where a chart's numbers live, and where a table goes when a picture has taken its place on the page.
// The downloads write every row in the order given, whatever the window's table is sorted by or filtered to: a file
// is the data, and a spreadsheet sorts it again.
// Which window is open is `?data=<id>` in the address: Back closes it, and the address can be shared.
import { X } from "lucide-react";
import { usePathname } from "next/navigation";
import { type ReactNode, useEffect, useId, useRef } from "react";
import { fileName, MIME, saveFile, toCsv, toJson } from "@/lib/export";
import { plural } from "@/lib/format";
import { back, useUrlState } from "@/lib/location";
import type { Column } from "@/lib/table";
import { DataTable } from "./DataTable";

const DATA = { data: "" };

/** A table for the "View data" window. `id` names it in the address and in the downloads' file names
 *  ("usage-lanes-<id>-2026-12-21.csv"): short, lower case, unique on its page. */
export type TableData<T> = {
  id: string; columns: readonly Column<T>[]; rows: readonly T[]; keyOf?: (row: T) => string;
  /** The window's heading; a ChartCard gives its own title. */
  title?: string;
  /** A line under the heading: what the rows are, or what they leave out. */
  note?: ReactNode;
};

/** The link, and the window it opens. `label` is the link's words. */
export function ViewData<T>({ id, title = "Data", columns, rows, keyOf, note, label = "View data" }: TableData<T> & { label?: string }) {
  const { state, push, set } = useUrlState(DATA);
  const pathname = usePathname();
  const dialog = useRef<HTMLDialogElement>(null);
  const pushed = useRef(false); // this page added the history entry, so Back is the way to close
  const heading = useId();
  const shown = state.data === id;
  const open = () => {
    if (new URLSearchParams(window.location.search).get("data") === id) return; // a second click of a double-click
    pushed.current = true;
    push({ data: id });
  };
  const close = () => {
    if (pushed.current) { pushed.current = false; back(); } else set({ data: "" }); // opened from a link: nothing to go back to
  };
  useEffect(() => {
    const d = dialog.current;
    if (!d) return;
    if (shown && !d.open) d.showModal();
    if (!shown && d.open) d.close(); // the browser puts the keyboard back on the link
  }, [shown]);
  const save = (ext: "csv" | "json") => saveFile(fileName(pathname, id, ext), MIME[ext], (ext === "csv" ? toCsv : toJson)(columns, rows));
  return (
    <>
      <button type="button" className="view-data" aria-haspopup="dialog" onClick={open}>{label}</button>
      <dialog ref={dialog} className="data-modal" aria-labelledby={heading}
        onClose={() => { if (shown) close(); /* Escape */ }}
        onMouseDown={(e) => { if (e.target === e.currentTarget) close(); /* the dimmed page around it */ }}>
        {shown && (
          <div className="in">
            <header>
              <div>
                <h2 id={heading}>{title}</h2>
                <p className="hint">{note != null && <>{note} · </>}{plural(rows.length, "row")}</p>
              </div>
              <div className="tools">
                <button type="button" className="btn" onClick={() => save("csv")} disabled={!rows.length} title={fileName(pathname, id, "csv")}>CSV</button>
                <button type="button" className="btn" onClick={() => save("json")} disabled={!rows.length} title={fileName(pathname, id, "json")}>JSON</button>
                <button type="button" className="btn" aria-label="Close" title="Close (Esc)" onClick={close}><X size={14} aria-hidden="true" /></button>
              </div>
            </header>
            <DataTable columns={columns} rows={rows} keyOf={keyOf} label={title} keep={false} empty="No rows." />
          </div>
        )}
      </dialog>
    </>
  );
}
