"use client";
import { useEffect, useRef, useState } from "react";

/** A search field that reports what was typed once the typing pauses, so a list isn't read again on every key. */
export function SearchBox({ value, onChange, label, placeholder = label }: {
  value: string; onChange: (v: string) => void; label: string; placeholder?: string;
}) {
  const [text, setText] = useState(value);
  const [was, setWas] = useState(value);
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  if (value !== was) { // changed from outside (Back, a cleared filter), or the report of this field's own text
    setWas(value);
    if (value !== text.trim()) setText(value);
  }
  useEffect(() => () => clearTimeout(timer.current), []);
  return (
    <input type="search" value={text} aria-label={label} placeholder={placeholder} onChange={(e) => {
      const next = e.target.value;
      setText(next);
      clearTimeout(timer.current);
      timer.current = setTimeout(() => onChange(next.trim()), 250);
    }} />
  );
}
