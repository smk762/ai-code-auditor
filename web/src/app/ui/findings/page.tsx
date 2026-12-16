import type { Metadata } from "next";
import { FindingsPage } from "./FindingsPage";

export const metadata: Metadata = { title: "Findings" };
export default function Page() { return <FindingsPage />; }
