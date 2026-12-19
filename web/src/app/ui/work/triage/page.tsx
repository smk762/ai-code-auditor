import type { Metadata } from "next";
import { TriagePage } from "./TriagePage";

export const metadata: Metadata = { title: "Triage" };
export default function Page() { return <TriagePage />; }
