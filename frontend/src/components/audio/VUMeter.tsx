interface VUMeterProps {
  level: number; // 0..1
}

export function VUMeter({ level }: VUMeterProps) {
  // Keep malformed/negative samples from producing an invalid CSS width.
  const normalized = Number.isFinite(level) ? Math.min(1, Math.max(0, level)) : 0;
  const colorClass = normalized > 0.8 ? "peak" : normalized > 0.4 ? "mid" : "low";
  const width = normalized * 100;
  const percentage = Math.round(width);

  return (
    <div className="vu-meter-container">
      <div className="vu-label">
        <span>Input Level:</span>
        <span>{percentage}%</span>
      </div>
      <div
        className="vu-meter-track"
        role="meter"
        aria-label="Microphone input level"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percentage}
      >
        <div 
          className={`vu-meter-fill ${colorClass}`} 
          style={{ width: `${width}%` }} 
        />
      </div>
    </div>
  );
}
