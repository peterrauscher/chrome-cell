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

	CellAppName = "chrome-cell"
	ManagedBy   = "chrome-cell-operator"

	// AnnotationOnRelease tells the gateway what to do with a cell when its
	// session ends: OnReleaseDelete or OnReleaseRetain. The operator sets it on
	// the pod template.
	AnnotationOnRelease = "chrome-cell.peterrauscher.dev/on-release"
	// AnnotationLease is present while a session holds the cell. Only the
	// gateway writes it; the operator only checks its presence.
	AnnotationLease = "chrome-cell.peterrauscher.dev/lease"
	// AnnotationDraining set to DrainingTrue means the cell is about to be
	// removed or replaced and must not be leased. Only the operator writes it.
	AnnotationDraining = "chrome-cell.peterrauscher.dev/draining"

	OnReleaseDelete = "delete"
	OnReleaseRetain = "retain"
	DrainingTrue    = "true"
)

// Condition types and reasons reported in BrowserPool status.
const (
	// ConditionReady is True when at least the desired number of cells are ready.
	ConditionReady      = "Ready"
	ReasonCellsReady    = "CellsReady"
	ReasonCellsNotReady = "CellsNotReady"

	// ConditionScaleDownBlocked is True while a leased trailing cell keeps the
	// pool from shrinking to its target.
	ConditionScaleDownBlocked = "ScaleDownBlocked"
	ReasonCellLeased          = "CellLeased"
	ReasonNotBlocked          = "NotBlocked"

	// ConditionUpToDate is True when every cell runs the current pod template.
	ConditionUpToDate         = "UpToDate"
	ReasonAllCellsUpdated     = "AllCellsUpdated"
	ReasonRolloutInProgress   = "RolloutInProgress"
	ReasonOutdatedCellsLeased = "OutdatedCellsLeased"
	ReasonRevisionUnknown     = "RevisionUnknown"
)
