import type { Metadata } from "next";
import { ActivityPage } from "./ActivityPage";

export const metadata: Metadata = { title: "Agent activity" };
export default function Page() { return <ActivityPage />; }
