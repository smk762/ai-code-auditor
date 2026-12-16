import type { Metadata } from "next";
import { McpPage } from "./McpPage";

export const metadata: Metadata = { title: "MCP" };
export default function Page() { return <McpPage />; }
