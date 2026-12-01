import { useRef, useState } from 'react';

type Props = {
  disabled: boolean;
  onFile: (file: File) => void;
  onError: (message: string) => void;
};

export default function LogDropZone({ disabled, onFile, onError }: Props) {
  const input = useRef<HTMLInputElement>(null);
  const depth = useRef(0);
  const [dragging, setDragging] = useState(false);
  function accept(files: FileList | null): void {
    if (disabled) return;
    if (!files || files.length !== 1) {
      onError('Choose exactly one monthly log file. Multiple files and folders are not supported.');
      return;
    }
    onFile(files[0]);
  }
  return (
    <div
      className={`drop-zone ${dragging ? 'drag-active' : ''}`}
      onDragEnter={(event) => {
        event.preventDefault();
        depth.current += 1;
        if (!disabled) setDragging(true);
      }}
      onDragOver={(event) => {
        event.preventDefault();
        event.dataTransfer.dropEffect = disabled ? 'none' : 'copy';
      }}
      onDragLeave={(event) => {
        event.preventDefault();
        depth.current = Math.max(0, depth.current - 1);
        if (!depth.current) setDragging(false);
      }}
      onDrop={(event) => {
        event.preventDefault();
        depth.current = 0;
        setDragging(false);
        accept(event.dataTransfer.files);
      }}
    >
      <strong>Drop a synthetic monthly log here</strong>
      <span id="file-help">One device-YYYY-MM.log, up to 100 MB. Nothing is sent to Fabric when you drop or select a file.</span>
      <button type="button" className="secondary" disabled={disabled} onClick={() => input.current?.click()}>Choose log file</button>
      <input
        ref={input}
        className="visually-hidden"
        type="file"
        accept=".log,text/plain"
        aria-label="Select a synthetic monthly log"
        aria-describedby="file-help"
        disabled={disabled}
        onChange={(event) => {
          accept(event.target.files);
          event.target.value = '';
        }}
      />
    </div>
  );
}
