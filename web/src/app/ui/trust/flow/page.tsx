import type { Metadata } from "next";
import { FlowPage } from "./FlowPage";

export const metadata: Metadata = { title: "Trust flow" };
export default function Page() { return <FlowPage />; }
