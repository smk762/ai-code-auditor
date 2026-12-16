import type { Metadata } from "next";
import { PrsPage } from "./PrsPage";

export const metadata: Metadata = { title: "Pull requests" };
export default function Page() { return <PrsPage />; }
