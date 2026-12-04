package v1alpha1

// Labels and annotations on cell pods. They are the contract between the
// operator and the gateway; both sides must use exactly these keys.
const (
	// LabelName marks every cell pod; its value is CellAppName.
	LabelName = "app.kubernetes.io/name"
	// LabelInstance carries the name of the BrowserPool a cell belongs to.
	LabelInstance = "app.kubernetes.io/instance"
	// LabelManagedBy marks objects this operator owns; its value is ManagedBy.
	LabelManagedBy = "app.kubernetes.io/managed-by"
	// LabelTemplateHash identifies the pod template a cell was created from.
	// It is private to the operator, which uses it to find outdated cells.
	LabelTemplateHash = "chrome-cell.peterrauscher.dev/template-hash"
	// LabelLeased is set to "true" by the gateway in the same patch that
	// writes the lease, so a PodDisruptionBudget can protect leased cells.
	LabelLeased = "chrome-cell.peterrauscher.dev/leased"

	CellAppName = "chrome-cell"
	ManagedBy   = "chrome-cell-operator"

	// AnnotationLease is present while a session holds the cell. Only the
	// gateway writes it; the operator only checks its presence.
	AnnotationLease = "chrome-cell.peterrauscher.dev/lease"
)

// Condition types and reasons reported in BrowserPool status.
const (
	// ConditionReady is True when at least the desired number of cells are ready.
	ConditionReady      = "Ready"
	ReasonCellsReady    = "CellsReady"
	ReasonCellsNotReady = "CellsNotReady"

	// ConditionUpToDate is True when every cell runs the current pod template.
	ConditionUpToDate         = "UpToDate"
	ReasonAllCellsUpdated     = "AllCellsUpdated"
	ReasonRolloutInProgress   = "RolloutInProgress"
	ReasonOutdatedCellsLeased = "OutdatedCellsLeased"
)
