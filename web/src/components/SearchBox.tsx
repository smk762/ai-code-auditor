"use client";
import { useEffect, useEffectEvent, useState } from "react";

/** A search field that reports what was typed once the typing pauses, so a list isn't read again on every key. */
export function SearchBox({ value, onChange, label, placeholder = label }: {
  value: string; onChange: (v: string) => void; label: string; placeholder?: string;
}) {
  const [text, setText] = useState(value);
  const [was, setWas] = useState(value);
  const [told, setTold] = useState(value); // the last value reported: its echo can come after more was typed
  const [typing, setTyping] = useState(false);
  if (value !== was) {
    setWas(value);
    if (value !== told) { // changed from outside (Back, a cleared filter): it wins over what is not reported yet
      setText(value);
      setTold(value);
      setTyping(false);
    }
  }
  const report = useEffectEvent((v: string) => {
    setTyping(false);
    setTold(v);
    onChange(v);
  });
  useEffect(() => {
    if (!typing) return;
    const timer = setTimeout(() => report(text.trim()), 250);
    return () => clearTimeout(timer);
  }, [text, typing]);
  return (
    <input type="search" value={text} aria-label={label} placeholder={placeholder}
      onChange={(e) => { setText(e.target.value); setTyping(true); }} />
  );
}
