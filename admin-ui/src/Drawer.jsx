import { useEffect, useRef } from "react";
import Icon from "./Icon.jsx";

/** A panel over the right side of the page. <dialog> handles Escape and keyboard focus. */
export default function Drawer({ title, subtitle, onClose, wide, children }) {
  const dialog = useRef(null);
  useEffect(() => {
    const element = dialog.current;
    element.showModal();
    return () => element.close();
  }, []);
  // The dialog has no padding, so a press on it, not on its content, is outside the panel.
  const onPress = (event) => event.target === dialog.current && onClose();

  return (
    <dialog ref={dialog} className={wide ? "drawer wide" : "drawer"} aria-label={title} onMouseDown={onPress}
      onCancel={(event) => { event.preventDefault(); onClose(); }}>
      <div className="drawer-body">
        <div className="drawer-head">
          <div>
            <h2>{title}</h2>
            <span className="muted">{subtitle}</span>
          </div>
          <button className="ghost" aria-label="Close" onClick={onClose}><Icon name="close" /></button>
        </div>
        {children}
      </div>
    </dialog>
  );
}
