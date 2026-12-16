"use client";
import { useEffect, useState } from "react";

/** A text field over a value kept in the address: the field changes at once, the address (and so the request) once
 *  typing pauses. Bound straight to the address, which updates a moment later, the caret jumps. */
export function useTyped(value: string, onChange: (text: string) => void): [string, (text: string) => void] {
  const [text, setText] = useState(value);
  useEffect(() => {
    if (text === value) return;
    const t = setTimeout(() => onChange(text), 200);
    return () => clearTimeout(t);
  }, [text, value, onChange]);
  return [text, setText];
}
