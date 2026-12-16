import type { Metadata } from "next";
import { QueuePage } from "./QueuePage";

export const metadata: Metadata = { title: "Work" };
export default function Page() { return <QueuePage />; }
