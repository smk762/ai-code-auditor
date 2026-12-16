"use client";
import { useEffect, useState } from "react";

/** A text field over a value kept in the address: the field changes at once, the address (and so the request) once
 *  typing pauses. Bound straight to the address, which updates a moment later, the caret jumps. */
export function useTyped(value: string, onChange: (text: string) => void): [string, (text: string) => void] {
  const [text, setText] = useState(value);
  const [was, setWas] = useState(value);
  const [sent, setSent] = useState(value); // what this field last put in the address
  if (value !== was) {
    setWas(value);
    // Changed by something else (a menu link, Back): the field follows it, or it would put its old text back.
    if (value !== sent) { setSent(value); setText(value); }
  }
  useEffect(() => {
    if (text === value) return;
    const t = setTimeout(() => { setSent(text); onChange(text); }, 200);
    return () => clearTimeout(t);
  }, [text, value, onChange]);
  return [text, setText];
}
