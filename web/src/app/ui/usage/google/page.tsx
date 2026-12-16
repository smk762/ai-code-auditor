import type { Metadata } from "next";
import { GooglePage } from "../GooglePage";

export const metadata: Metadata = { title: "Google usage" };
export default function Page() { return <GooglePage />; }
