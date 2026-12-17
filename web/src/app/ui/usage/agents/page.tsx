import type { Metadata } from "next";
import { AgentsPage } from "../AgentsPage";

export const metadata: Metadata = { title: "Spend by agent" };
export default function Page() { return <AgentsPage />; }
