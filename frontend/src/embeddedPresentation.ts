export const embeddedPresentationPath = window.location.pathname.replace(/\/$/, "");
export const isPaghePresentation = embeddedPresentationPath === "/presentazione-paghe";
export const isEmbeddedPresentation = isPaghePresentation || embeddedPresentationPath === "/presentazione-cpeople";
