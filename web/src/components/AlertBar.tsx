"use client";
import { TriangleAlert } from "lucide-react";
import { barText } from "@/lib/alerts";
import { useApi } from "@/lib/api";
import { AppLink } from "./AppLink";

/** Across the top of every page while something that stops scheduled work is down. This site is served apart from the
 *  API, so an API that doesn't answer is said here too; a 404 is an API older than this page. */
export function AlertBar() {
  const { data, error } = useApi("/audit/alerts.json", undefined, { poll: 60_000, mine: true });
  const text = error && !error.startsWith("404") ? `The audit API can't say what is down: ${error}` : barText(data?.alerts ?? []);
  if (!text) return null;
  return (
    <p className="alert-bar" role="status">
      <TriangleAlert size={16} aria-hidden="true" /><span>{text}</span><AppLink href="/ui/timers#down">What to do</AppLink>
    </p>
  );
}
