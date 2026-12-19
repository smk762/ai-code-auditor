import type { Metadata } from "next";
import { FixesPage } from "../Fixes";

export const metadata: Metadata = { title: "PR fixes" };
export default function Page() { return <FixesPage />; }
