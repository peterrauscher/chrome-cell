package controller

import (
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	chromecellv1alpha1 "github.com/peterrauscher/chrome-cell/operator/api/v1alpha1"
)

// goldenHash pins the rendering of the pool below. Every change to how cells
// are rendered changes it and rolls every idle cell of every pool once the
// new operator runs. Update it only for a rendering change you mean to ship.
const goldenHash = "4e815d7b11e70d0c"

// A template hash that drifts without a spec change would roll every cell.
func TestCellTemplateHash(t *testing.T) {
	pool := func(image string) *chromecellv1alpha1.BrowserPool {
		return &chromecellv1alpha1.BrowserPool{
			ObjectMeta: metav1.ObjectMeta{Name: "pool", Namespace: "ns"},
			Spec: chromecellv1alpha1.BrowserPoolSpec{Cell: chromecellv1alpha1.CellSpec{
				Image:        image,
				Profile:      &chromecellv1alpha1.ProfileSpec{},
				NodeSelector: map[string]string{"a": "1", "b": "2", "c": "3", "d": "4", "e": "5", "f": "6"},
			}},
		}
	}
	hashOf := func(p *chromecellv1alpha1.BrowserPool) string {
		template, hash, err := cellTemplate(p)
		if err != nil {
			t.Fatal(err)
		}
		// Instantiating cells must not leak per-cell fields into the template.
		cellPod(p, &template, hash, 0)
		cellPod(p, &template, hash, 1)
		_, again, err := cellTemplate(p)
		if err != nil {
			t.Fatal(err)
		}
		if again != hash {
			t.Fatalf("hash changed after instantiating cells: %s then %s", hash, again)
		}
		return hash
	}

	if got := hashOf(pool("img:1")); got != goldenHash {
		t.Fatalf("cell rendering changed: hash %s, golden %s", got, goldenHash)
	}
	if hashOf(pool("img:2")) == goldenHash {
		t.Fatal("hash ignores the image")
	}
}
