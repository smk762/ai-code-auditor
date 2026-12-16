import type { Metadata } from "next";
import { EvidencePage } from "./EvidencePage";

export const metadata: Metadata = { title: "Trust evidence" };
export default function Page() { return <EvidencePage />; }
