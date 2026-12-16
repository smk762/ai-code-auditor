"use client";
import { useState } from "react";
import type { Loaded } from "./api";

/** The answer on screen: the current one, or the last one while a new filter loads, so the filters' choices and the
 *  page's height don't vanish between two answers. Nothing once a read fails with no answer of its own. */
export function useKept<T>({ data, error }: Loaded<T>): T | undefined {
  const [kept, setKept] = useState(data);
  if (data !== undefined && data !== kept) setKept(data);
  return data ?? (error ? undefined : kept);
}
