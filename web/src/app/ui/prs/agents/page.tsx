import type { Metadata } from "next";
import { AgentPrsPage } from "../AgentPrs";

export const metadata: Metadata = { title: "Agent PRs" };
export default function Page() { return <AgentPrsPage />; }
