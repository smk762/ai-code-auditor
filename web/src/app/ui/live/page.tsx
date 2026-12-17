import type { Metadata } from "next";
import { LivePage } from "./LivePage";

export const metadata: Metadata = { title: "Live" };
export default function Page() { return <LivePage />; }
