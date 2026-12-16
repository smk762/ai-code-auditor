import type { Metadata } from "next";
import { RelabelPage } from "./RelabelPage";

export const metadata: Metadata = { title: "Class relabel" };
export default function Page() { return <RelabelPage />; }
