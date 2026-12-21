import type { Metadata } from "next";
import { DroppedPage } from "./DroppedPage";

export const metadata: Metadata = { title: "Dropped findings" };
export default function Page() { return <DroppedPage />; }
