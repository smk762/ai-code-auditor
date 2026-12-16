import type { Metadata } from "next";
import { UsagePage } from "./UsagePage";

export const metadata: Metadata = { title: "Agent usage" };
export default function Page() { return <UsagePage />; }
