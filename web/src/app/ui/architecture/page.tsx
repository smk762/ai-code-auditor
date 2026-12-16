import type { Metadata } from "next";
import { ViolationsPage } from "./ViolationsPage";

export const metadata: Metadata = { title: "Architecture violations" };
export default function Page() { return <ViolationsPage />; }
