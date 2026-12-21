import type { Metadata } from "next";
import { QueuesPage } from "./QueuesPage";

export const metadata: Metadata = { title: "Labelling queues" };
export default function Page() { return <QueuesPage />; }
