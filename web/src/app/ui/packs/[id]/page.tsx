import type { Metadata } from "next";
import { PackPage } from "../PackPage";

export const metadata: Metadata = { title: "Pack" };
export const dynamicParams = false;
// One placeholder, served for every id (routes.mjs); the page reads the id from the address bar.
export const generateStaticParams = () => [{ id: "_" }];
export default function Page() { return <PackPage />; }
