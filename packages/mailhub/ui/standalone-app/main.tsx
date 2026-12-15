import { createRoot } from "react-dom/client";
import { ResumeScreeningWorkspace as MailWorkspace } from "../src/resume-screening.js";
import "../src/styles.css";
import "./app.css";

const root = document.getElementById("root");
if (!root) throw new Error("MailHub workspace root is missing.");

// Do not enable React StrictMode here: the fragment contains a one-time session
// bootstrap token, and development double-mounts would exchange it twice.
createRoot(root).render(<MailWorkspace />);
